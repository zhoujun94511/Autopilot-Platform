"""Phase 3: RAG 分块、RRF 融合、PgVectorStore、Prompt 版本注册表与离线 AI 评测套件测试。"""

from __future__ import annotations

import hashlib
import json
from dataclasses import FrozenInstanceError
from pathlib import Path
from typing import Any

import pytest

from autopilot_platform.platform.ai.eval_harness import (
    evaluate_case_generation,
    evaluate_rag_recall,
)
from autopilot_platform.platform.ai.prompt_registry import (
    PromptTemplate,
    get_prompt,
    list_prompts,
)
from autopilot_platform.platform.rag import vector_index_sqlite as sqlite_store
from autopilot_platform.platform.rag.chunking import chunk_text
from autopilot_platform.platform.rag.pgvector_store import (
    PgVectorStore,
    PgVectorUnavailableError,
    format_pgvector,
    get_pgvector_store,
    parse_pgvector,
)
from autopilot_platform.platform.rag.vector_store_base import VectorStore


# ---------------------------------------------------------------------------
# 1. RAG Chunking
# ---------------------------------------------------------------------------


def test_chunk_text_empty_and_short() -> None:
    assert chunk_text("") == []
    assert chunk_text("   \n\t  ") == []
    short = "用户登录成功后跳转到首页。"
    assert chunk_text(short, max_chars=800, overlap=120) == [short]


def test_chunk_text_long_cjk_boundaries_and_overlap() -> None:
    sentences = [
        "第一条规则：用户连续输入错误密码五次后账号锁定十五分钟。",
        "第二条规则：短信验证码有效期为五分钟，过期需重新获取！",
        "第三条规则：是否允许同一账号在多台移动设备同时登录？",
        "第四条规则：支付退款将在三个工作日内原路退回；如有异常请联系客服。",
        "第五条规则：订单取消后已使用的优惠券自动返还至用户账户。\n",
        "第六条规则：风控拦截触发后需人工复核并记录审计日志。",
    ]
    long_text = "".join(sentences)
    chunks = chunk_text(long_text, max_chars=70, overlap=18)

    assert len(chunks) >= 3
    for chunk in chunks:
        assert len(chunk) <= 70
        assert chunk.strip() == chunk

    # 首块应在 CJK 句末标点或换行边界断开
    assert chunks[0][-1] in "。！？；\n"

    # 相邻分块之间应存在重叠内容
    overlap_detected = False
    for prev, nxt in zip(chunks, chunks[1:]):
        tail = prev[-12:]
        if any(tail[i : i + 6] in nxt for i in range(max(1, len(tail) - 5))):
            overlap_detected = True
            break
    assert overlap_detected


# ---------------------------------------------------------------------------
# 2. RRF Fusion & Reranker Hook
# ---------------------------------------------------------------------------


def test_rrf_score_formula() -> None:
    assert sqlite_store.rrf_score(None, None) == 0.0
    assert sqlite_store.rrf_score(1, None, k=60) == pytest.approx(1.0 / 61.0)
    assert sqlite_store.rrf_score(None, 2, k=60) == pytest.approx(1.0 / 62.0)
    assert sqlite_store.rrf_score(1, 1, k=60) == pytest.approx(2.0 / 61.0)
    # 双路命中应高于单路第一名
    assert sqlite_store.rrf_score(2, 2, k=60) > sqlite_store.rrf_score(1, None, k=60)


def test_sqlite_hybrid_search_rrf_and_reranker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MC_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("AP_RAG_HYBRID", "1")
    sqlite_store.save_project(
        "proj-rrf",
        {
            "embedder": "mock",
            "embedder_model": "m1",
            "embedding_dim": 2,
            "items": {
                "vec_only": {
                    "content_hash": "h1",
                    "title": "general doc",
                    "category": "doc",
                    "content": "unrelated keywords alpha beta",
                    "vector": [0.75, 0.66],
                },
                "both_hit": {
                    "content_hash": "h2",
                    "title": "refund policy",
                    "category": "pay",
                    "content": "refund policy for cancelled orders",
                    "vector": [0.70, 0.71],
                },
            },
        },
    )

    hits, engine = sqlite_store.hybrid_search(
        "proj-rrf",
        query="refund policy",
        query_vector=[1.0, 0.0],
        top_k=5,
    )
    assert hits
    assert hits[0]["id"] == "both_hit"
    assert "rrf" in engine

    # 显式 rerank_fn 钩子可调整排序
    def reverse_rerank(_q: str, items: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return list(reversed(items))

    reranked_hits, rerank_engine = sqlite_store.hybrid_search(
        "proj-rrf",
        query="refund policy",
        query_vector=[1.0, 0.0],
        top_k=5,
        rerank_fn=reverse_rerank,
    )
    assert reranked_hits[0]["id"] == hits[-1]["id"]
    assert rerank_engine.endswith("+rerank")


# ---------------------------------------------------------------------------
# 3. VectorStore Protocol & PgVectorStore (Mocked DB Session)
# ---------------------------------------------------------------------------


class _FakeResult:
    def __init__(self, rows: list[dict[str, Any]] | None = None, scalar_row: Any = None) -> None:
        self._rows = rows or []
        self._scalar_row = scalar_row

    def fetchone(self) -> Any:
        return self._scalar_row

    def mappings(self) -> _FakeResult:
        return self

    def first(self) -> dict[str, Any] | None:
        return self._rows[0] if self._rows else None

    def all(self) -> list[dict[str, Any]]:
        return list(self._rows)


class _MockPgSession:
    def __init__(
        self,
        *,
        extension_installed: bool = True,
        vec_rows: list[dict[str, Any]] | None = None,
        fts_rows: list[dict[str, Any]] | None = None,
    ) -> None:
        self.extension_installed = extension_installed
        self.vec_rows = vec_rows or []
        self.fts_rows = fts_rows or []
        self.executed: list[tuple[str, dict[str, Any]]] = []
        self.committed = False
        self.closed = False

    def execute(self, statement: Any, params: dict[str, Any] | None = None) -> _FakeResult:
        sql = str(statement)
        bound = dict(params or {})
        self.executed.append((sql, bound))

        if "pg_extension" in sql:
            return _FakeResult(scalar_row=(1,) if self.extension_installed else None)
        if "<=>" in sql:
            return _FakeResult(rows=self.vec_rows)
        if "plainto_tsquery" in sql:
            return _FakeResult(rows=self.fts_rows)
        if "FROM rag_project_meta" in sql:
            return _FakeResult(
                rows=[{"embedder": "openai", "embedder_model": "text-3", "embedding_dim": 2}]
            )
        if "FROM rag_index_items" in sql:
            return _FakeResult(
                rows=[
                    {
                        "item_id": "i1",
                        "content_hash": "abc",
                        "title": "Login",
                        "category": "auth",
                        "content": "login flow",
                        "embedding": "[0.6,0.8]",
                    }
                ]
            )
        return _FakeResult()

    def commit(self) -> None:
        self.committed = True

    def close(self) -> None:
        self.closed = True


def test_pgvector_store_disabled_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AP_RAG_BACKEND", raising=False)
    assert get_pgvector_store() is None
    store = PgVectorStore(session_factory=_MockPgSession)
    assert isinstance(store, VectorStore)
    with pytest.raises(PgVectorUnavailableError, match="AP_RAG_BACKEND=pgvector"):
        store.hybrid_search("p1", query="login", query_vector=[1.0, 0.0], top_k=3)


def test_pgvector_store_unavailable_extension_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AP_RAG_BACKEND", "pgvector")
    sess = _MockPgSession(extension_installed=False)
    store = PgVectorStore(session_factory=lambda: sess)
    with pytest.raises(PgVectorUnavailableError, match="pgvector extension"):
        store.hybrid_search("p1", query="login", query_vector=[1.0, 0.0], top_k=3)
    assert sess.closed


def test_pgvector_store_sql_and_rrf_fusion(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AP_RAG_BACKEND", "pgvector")
    sess = _MockPgSession(
        extension_installed=True,
        vec_rows=[
            {"item_id": "v1", "title": "Vec Top", "category": "doc", "dist": 0.2},
            {"item_id": "both", "title": "Dual Hit", "category": "auth", "dist": 0.35},
        ],
        fts_rows=[
            {"item_id": "both", "title": "Dual Hit", "category": "auth", "fts_score": 0.9},
            {"item_id": "f1", "title": "FTS Only", "category": "auth", "fts_score": 0.4},
        ],
    )
    store = get_pgvector_store(session_factory=lambda: sess)
    assert store is not None

    hits, engine = store.hybrid_search("p1", query="auth login", query_vector=[1.0, 0.0], top_k=3)
    assert engine.startswith("pgvector+tsvector+rrf")
    assert [h["id"] for h in hits][:2] == ["both", "v1"]
    assert any("embedding <=> :q_vec" in sql for sql, _ in sess.executed)
    assert any("to_tsvector" in sql and "plainto_tsquery" in sql for sql, _ in sess.executed)

    # CRUD methods & vector serialization
    assert format_pgvector([0.5, 1.0]) == "[0.5,1]"
    assert parse_pgvector("[0.5,1.0]") == [0.5, 1.0]

    loaded = store.load_project("p1")
    assert loaded["embedder"] == "openai"
    assert loaded["items"]["i1"]["vector"] == [0.6, 0.8]

    saved_uri = store.save_project(
        "p1",
        {
            "embedder": "openai",
            "embedder_model": "text-3",
            "items": {"i1": {"title": "T", "content": "C", "vector": [1.0, 0.0]}},
        },
    )
    assert saved_uri.startswith("pgvector://")
    assert sess.committed

    store.delete_item("p1", "i1")
    store.clear_project("p1")


# ---------------------------------------------------------------------------
# 4. Prompt Version Registry
# ---------------------------------------------------------------------------


def test_prompt_registry_defaults_and_overrides(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AP_PROMPT_OVERRIDES_JSON", raising=False)

    for key in (
        "design_chat_system",
        "case_generation_system",
        "requirement_analysis_system",
    ):
        tpl = get_prompt(key)
        assert isinstance(tpl, PromptTemplate)
        assert tpl.key == key
        assert tpl.version == "1.0.0"
        assert tpl.sha256 == hashlib.sha256(tpl.content.encode("utf-8")).hexdigest()
        with pytest.raises(FrozenInstanceError):
            tpl.version = "2.0.0"  # type: ignore[misc]

    # 按指定版本号查询
    exact = get_prompt("design_chat_system", version="1.0.0")
    assert exact.version == "1.0.0"

    with pytest.raises(KeyError):
        get_prompt("nonexistent_prompt_key")

    # 环境变量 JSON 覆盖（对象形态 + 字符串形态）
    overrides = {
        "design_chat_system": {
            "version": "2.1.0",
            "content": "Custom Design Chat System Prompt v2.1",
        },
        "custom_eval_prompt": "Custom Eval System Prompt",
    }
    monkeypatch.setenv("AP_PROMPT_OVERRIDES_JSON", json.dumps(overrides))

    overridden = get_prompt("design_chat_system")
    assert overridden.version == "2.1.0"
    assert overridden.content == "Custom Design Chat System Prompt v2.1"
    # 仍可显式回查内置旧版本
    assert get_prompt("design_chat_system", version="1.0.0").version == "1.0.0"

    custom = get_prompt("custom_eval_prompt")
    assert custom.version == "override"
    assert custom.content == "Custom Eval System Prompt"

    listed = {row["key"]: row for row in list_prompts()}
    assert listed["design_chat_system"]["source"] == "override"
    assert listed["design_chat_system"]["version"] == "2.1.0"
    assert listed["case_generation_system"]["source"] == "builtin"
    assert listed["custom_eval_prompt"]["source"] == "override"

    # 非法 JSON 优雅降级
    monkeypatch.setenv("AP_PROMPT_OVERRIDES_JSON", "{invalid-json")
    assert get_prompt("design_chat_system").version == "1.0.0"


# ---------------------------------------------------------------------------
# 5. Offline AI Eval Harness
# ---------------------------------------------------------------------------


def test_evaluate_rag_recall_metrics() -> None:
    samples = [
        {"query": "登录锁定", "expected_ids": ["k1", "k2"]},
        {"query": "支付退款", "expected_ids": ["k3"]},
        {"query": "未命中查询", "expected_ids": ["k9"]},
    ]
    mock_index = {
        "登录锁定": [{"id": "k1"}, {"id": "k_other"}, {"id": "k2"}],
        "支付退款": [{"id": "k_other"}, {"id": "k3"}],
        "未命中查询": [{"id": "k_other"}],
    }

    report = evaluate_rag_recall(
        samples,
        lambda q, top_k: mock_index.get(q, [])[:top_k],
        top_k=3,
    )
    assert report["sample_count"] == 3
    assert report["top_k"] == 3
    # sample1 recall=1.0, rr=1.0; sample2 recall=1.0, rr=0.5; sample3 recall=0.0, rr=0.0
    assert report["recall_at_k"] == pytest.approx(2.0 / 3.0, abs=1e-4)
    assert report["mrr"] == pytest.approx(1.5 / 3.0, abs=1e-4)
    assert len(report["samples"]) == 3
    assert report["samples"][0]["hit"] is True
    assert report["samples"][2]["hit"] is False


def test_evaluate_case_generation_with_quality_check() -> None:
    samples = [
        {
            "id": "req-good",
            "requirement": "用户输入账号和密码点击登录按钮后进入系统首页",
        },
        {
            "id": "req-bad",
            "requirement": "用户提交支付订单后扣款成功",
        },
    ]

    def fake_generator(req: str) -> list[dict[str, Any]]:
        if "登录" in req:
            return [
                {
                    "title": "账号密码正常登录进入首页",
                    "logical_steps": ["在登录页输入账号和密码", "点击登录按钮"],
                    "expected_results": ["页面跳转至系统首页并展示用户欢迎信息"],
                    "intent_steps": [
                        {"action": "type", "target": "账号输入框", "value": "tester"},
                        {"action": "click", "target": "登录按钮"},
                        {
                            "action": "assert",
                            "target": "系统首页",
                            "expected_result": "页面跳转至系统首页并展示用户欢迎信息",
                        },
                    ],
                }
            ]
        # 低质量用例：包含底层 xpath 定位器和模糊词，且缺少期望结果
        return [
            {
                "title": "支付测试",
                "logical_steps": ["使用 driver.find_element(xpath='//btn') 点击对应按钮"],
                "expected_results": [],
            }
        ]

    report = evaluate_case_generation(samples, fake_generator, min_score=0.6)
    assert report["sample_count"] == 2
    assert report["passed_count"] == 1
    assert report["pass_rate"] == pytest.approx(0.5, abs=1e-4)
    assert 0.0 < report["avg_quality_score"] < 1.0
    assert len(report["failures"]) == 1
    assert report["failures"][0]["sample_id"] == "req-bad"
    assert report["failures"][0]["issues"]
