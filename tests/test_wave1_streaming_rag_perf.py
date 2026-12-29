"""Wave 1 & 3 regression tests: async SSE delta-only streaming & RAG lock-free embedding."""

from __future__ import annotations

import inspect
import json
import threading
from types import SimpleNamespace

from fastapi.testclient import TestClient

from autopilot_platform.platform.api.design_chat_routes import api_chat_stream
from autopilot_platform.platform.app import create_app
from autopilot_platform.platform.core.db import reset_engine
from autopilot_platform.platform.rag import index_builder


def test_api_chat_stream_is_async_and_no_route_db_dep():
    assert inspect.iscoroutinefunction(api_chat_stream)
    sig = inspect.signature(api_chat_stream)
    assert "db" not in sig.parameters


def test_api_chat_stream_delta_only_chunks_and_full_on_end(tmp_path, monkeypatch):
    db_path = tmp_path / "mc_stream_test.db"
    url = f"sqlite:///{db_path.as_posix()}"
    monkeypatch.setenv("MC_ARTIFACTS_DIR", str(tmp_path / "artifacts"))
    monkeypatch.setenv("MC_ADMIN_USER", "admin")
    monkeypatch.setenv("MC_ADMIN_PASSWORD", "admin")
    monkeypatch.setenv("MC_SCHEDULE_ENABLED", "0")
    monkeypatch.setenv("MC_RUNTIME_CONFIG", str(tmp_path / "mc_runtime_config.json"))
    monkeypatch.setenv("MC_JOB_LOGS_DIR", str(tmp_path / "job_logs"))
    monkeypatch.setenv("MC_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("AP_AI_PROVIDER", "openai")
    monkeypatch.setenv("AP_AI_API_KEY", "sk-test")
    monkeypatch.setenv("AP_AI_BASE_URL", "https://example.test/v1")
    monkeypatch.setenv("AP_AI_MODEL", "gpt-test")
    reset_engine()
    from autopilot_platform.platform.ops.runtime_config import reload_runtime_config

    reload_runtime_config()
    app = create_app(database_url=url)

    def fake_stream(_messages, **_kwargs):
        yield "第一段"
        yield "第二段"

    monkeypatch.setattr(
        "autopilot_platform.platform.ai.ai_client.chat_completions_stream",
        fake_stream,
    )

    with TestClient(app) as client:
        r = client.post("/api/v1/auth/login", json={"username": "admin", "password": "admin"})
        assert r.status_code == 200
        headers = {"Authorization": f"Bearer {r.json()['access_token']}"}
        sr = client.post("/api/v1/design/chat/sessions", headers=headers, json={"title": "stream-test"})
        assert sr.status_code == 200
        sid = sr.json()["id"]

        events: list[dict] = []
        with client.stream(
            "POST",
            "/api/v1/design/chat/stream",
            headers=headers,
            json={"session_id": sid, "message": "你好"},
        ) as resp:
            assert resp.status_code == 200
            buf = ""
            for chunk in resp.iter_bytes():
                buf += chunk.decode("utf-8")
                while "\n\n" in buf:
                    part, buf = buf.split("\n\n", 1)
                    for line in part.split("\n"):
                        if line.startswith("data:"):
                            events.append(json.loads(line[5:].strip()))

        chunk_events = [e for e in events if e.get("type") == "chunk"]
        end_events = [e for e in events if e.get("type") == "end"]
        assert [e.get("content") for e in chunk_events] == ["第一段", "第二段"]
        assert all("full_response" not in e for e in chunk_events)
        assert len(end_events) == 1
        assert end_events[0].get("full_response") == "第一段第二段"

        # Verify persistence via second short-lived DB session
        mr = client.get(f"/api/v1/design/chat/sessions/{sid}/messages", headers=headers)
        assert mr.status_code == 200
        msgs = mr.json()
        assert any(m.get("role") == "assistant" and m.get("content") == "第一段第二段" for m in msgs)


def test_rag_ensure_index_vectors_does_not_hold_project_lock_during_embed(tmp_path, monkeypatch):
    monkeypatch.setenv("MC_DATA_DIR", str(tmp_path / "data"))
    pid = "proj-lock-check"
    entered = threading.Event()
    proceed = threading.Event()
    lock_acquired_by_peer = {"ok": False}

    class _BlockingEmbedder:
        name = "remote_test"
        model = "emb-v1"

        def embed_texts(self, texts):
            entered.set()
            assert proceed.wait(timeout=3.0), "peer thread failed to acquire project lock"
            return [[1.0, 0.0, 0.0] for _ in texts]

    rows = [SimpleNamespace(id="k1", title="T1", content="C1", category="general")]
    t = threading.Thread(
        target=lambda: index_builder.ensure_index_vectors(pid, rows, _BlockingEmbedder()),
        daemon=True,
    )
    t.start()
    assert entered.wait(timeout=3.0)

    # Another thread must be able to acquire the project lock while embed_texts is in flight!
    proj_lock = index_builder._project_lock(pid)
    acquired = proj_lock.acquire(blocking=False)
    try:
        lock_acquired_by_peer["ok"] = acquired
    finally:
        if acquired:
            proj_lock.release()
    proceed.set()
    t.join(timeout=5.0)
    assert not t.is_alive()
    assert lock_acquired_by_peer["ok"] is True
