"""Round-2 Wave D 平台后端（RAG 缓存/余弦/中文检索、制品 META 哈希、并行最差状态聚合、Anthropic 多轮角色规整、SAML/查询脱敏）回归测试。"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from autopilot_platform.platform.ai.ai_client import _build_anthropic_body
from autopilot_platform.platform.artifacts.artifact_manifest import (
    compute_artifact_content_sha256,
    validate_artifact_manifest,
)
from autopilot_platform.platform.core.query_privacy import RedactSensitiveQueryMiddleware
from autopilot_platform.platform.identity import oidc, saml
from autopilot_platform.platform.rag import index_builder, vector_index_sqlite


def test_rag_persists_embedder_model_and_skips_redundant_rewrite(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("MC_DATA_DIR", str(tmp_path))
    embed_calls: list[list[str]] = []

    class _FakeRemoteEmbedder:
        name = "openai"
        model = "text-embedding-3-small"

        def embed_texts(self, texts: list[str]) -> list[list[float]]:
            embed_calls.append(list(texts))
            return [[1.0, 0.0, 0.0, 0.0] for _ in texts]

    rows = [
        SimpleNamespace(id="k1", title="登录鉴权", content="连续中文句子没有空格分隔但包含关键业务规则", category="auth"),
        SimpleNamespace(id="k2", title="API token", content="english token with spaces", category="auth"),
    ]
    emb = _FakeRemoteEmbedder()

    v1 = index_builder.ensure_index_vectors("proj-rag-1", rows, emb)
    assert len(embed_calls) == 1
    assert set(v1.keys()) == {"k1", "k2"}

    save_calls: list[str] = []
    orig_save = index_builder.save_index
    monkeypatch.setattr(index_builder, "save_index", lambda pid, data: (save_calls.append(pid), orig_save(pid, data)))
    v2 = index_builder.ensure_index_vectors("proj-rag-1", rows, emb)
    assert len(embed_calls) == 1, "OpenAIEmbedder cache was invalidated on second query!"
    assert save_calls == [], "Unchanged read query triggered full SQLite rewrite!"
    assert v2 == v1


def test_rag_cosine_orthogonal_zero_and_cjk_not_dropped_by_fts_prefilter(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("MC_DATA_DIR", str(tmp_path))
    vector_index_sqlite.save_project(
        "proj-rag-2",
        {
            "embedder": "openai",
            "embedder_model": "m1",
            "embedding_dim": 2,
            "items": {
                "k_en": {
                    "content_hash": "h1",
                    "title": "login spec",
                    "category": "doc",
                    "content": "login token header format",
                    "vector": [0.0, 1.0],
                },
                "k_zh": {
                    "content_hash": "h2",
                    "title": "移动端手势登录规范",
                    "category": "doc",
                    "content": "用户在移动端连续三次输入错误手势密码后自动锁定账号十五分钟",
                    "vector": [1.0, 0.0],
                },
            },
        },
    )

    pure_hits, _engine = vector_index_sqlite.hybrid_search(
        "proj-rag-2",
        query="不存在的特殊词xyz",
        query_vector=[1.0, 0.0],
        top_k=5,
    )
    scores = {h["id"]: h["score"] for h in pure_hits}
    assert scores.get("k_zh", 0.0) == pytest.approx(1.0, abs=1e-4)
    assert scores.get("k_en", 0.0) == pytest.approx(0.0, abs=1e-4)

    mixed_hits, _engine2 = vector_index_sqlite.hybrid_search(
        "proj-rag-2",
        query="login 手势密码锁定",
        query_vector=[1.0, 0.0],
        top_k=5,
    )
    mixed_scores = {h["id"]: h["score"] for h in mixed_hits}
    assert "k_zh" in mixed_scores and mixed_scores["k_zh"] > 0.9


def test_meta_manifest_json_validates_against_artifact_root(tmp_path: Path) -> None:
    (tmp_path / "META").mkdir()
    (tmp_path / "test_login.tc.yaml").write_text("type: testcase\nname: login\nshells:\n  case: []\n", encoding="utf-8")
    manifest_path = tmp_path / "META" / "manifest.json"
    sha = compute_artifact_content_sha256(tmp_path, manifest_path=manifest_path)
    manifest_path.write_text(
        json.dumps(
            {
                "schema_version": "1.0",
                "project_id": "p1",
                "artifact_version": "1.0.0",
                "required_runtime_version": "0.2.0",
                "required_capabilities": [],
                "sha256": sha,
                "case_index": [{"relative_path": "test_login.tc.yaml"}],
            }
        ),
        encoding="utf-8",
    )
    res = validate_artifact_manifest(str(tmp_path))
    assert res["status"] == "valid", f"META/manifest.json failed validation: {res['errors']}"


def test_anthropic_body_strips_leading_assistant_and_coalesces_consecutive_roles() -> None:
    body = _build_anthropic_body(
        model="claude-sonnet-5-5",
        messages=[
            {"role": "system", "content": "You are QA."},
            {"role": "assistant", "content": "stale greeting"},
            {"role": "user", "content": "第一句"},
            {"role": "user", "content": "补充第二句"},
            {"role": "assistant", "content": "回复A"},
            {"role": "assistant", "content": "回复B"},
            {"role": "user", "content": "继续"},
        ],
        temperature=None,
        max_tokens=256,
    )
    msgs = body["messages"]
    assert [m["role"] for m in msgs] == ["user", "assistant", "user"]
    assert "第一句" in msgs[0]["content"] and "补充第二句" in msgs[0]["content"]


def test_query_privacy_redacts_access_token_before_response_start() -> None:
    seen_on_start: list[bytes] = []

    async def _app(scope, receive, send):
        assert b"secret-jwt-123" in scope["query_string"]
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"data: hi\n\n", "more_body": True})

    mw = RedactSensitiveQueryMiddleware(_app)
    scope = {"type": "http", "path": "/api/v1/jobs/j1/logs/stream", "query_string": b"access_token=secret-jwt-123&tail=1"}

    async def _send(message):
        if message.get("type") == "http.response.start":
            seen_on_start.append(bytes(scope["query_string"]))

    asyncio.run(mw(scope, None, _send))
    assert len(seen_on_start) == 1
    assert b"secret-jwt-123" not in seen_on_start[0]


def test_saml_disabled_gate_and_sso_redirect_omits_raw_refresh_token(monkeypatch) -> None:
    monkeypatch.setenv("MC_SAML_ENABLED", "0")
    with pytest.raises(RuntimeError):
        saml.sp_metadata_xml()

    user = SimpleNamespace(id="u1", username="alice", role="user")
    tok = SimpleNamespace(access_token="acc-1", refresh_token="ref-secret-999", user=user)
    assert "ref-secret-999" not in oidc.frontend_success_redirect(tok)
    assert "ref-secret-999" not in saml.frontend_success_redirect(tok)
