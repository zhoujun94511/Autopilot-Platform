"""Upload body limit middleware, authorise-before-spool and per-project artifact quota."""

from __future__ import annotations

import asyncio
import io
import os
import sys
import zipfile

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

pytest.importorskip("fastapi")
pytest.importorskip("sqlalchemy")

from fastapi.testclient import TestClient

from autopilot_platform.core.constants import DEFAULT_API_TOKEN
from autopilot_platform.platform.app import create_app
from autopilot_platform.platform.core.body_limit_middleware import (
    MULTIPART_OVERHEAD_BYTES,
    BodyLimitMiddleware,
    resolve_body_limit,
)
from autopilot_platform.platform.core.db import reset_engine

TOKEN = {"X-API-Token": DEFAULT_API_TOKEN}
MB = 1024 * 1024


@pytest.fixture()
def client(tmp_path, monkeypatch):
    url = f"sqlite:///{(tmp_path / 'mc_test.db').as_posix()}"
    monkeypatch.setenv("MC_ARTIFACTS_DIR", str(tmp_path / "artifacts"))
    monkeypatch.setenv("MC_ADMIN_USER", "admin")
    monkeypatch.setenv("MC_ADMIN_PASSWORD", "admin")
    monkeypatch.setenv("MC_SCHEDULE_ENABLED", "0")
    monkeypatch.setenv("MC_RUNTIME_CONFIG", str(tmp_path / "mc_runtime_config.json"))
    monkeypatch.setenv("MC_JOB_LOGS_DIR", str(tmp_path / "job_logs"))
    monkeypatch.setenv("MC_REQUIRE_ARTIFACT_MANIFEST", "0")
    reset_engine()
    from autopilot_platform.platform.ops.runtime_config import reload_runtime_config

    reload_runtime_config()
    app = create_app(database_url=url)
    with TestClient(app) as c:
        yield c
    reset_engine()
    reload_runtime_config()


def _zip(payload: bytes = b"type: testcase\nname: a\n", name: str = "demo/a.tc.yaml") -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(name, payload)
    return buf.getvalue()


def _upload(client, data: bytes | None = None, project_id: str = "p1", name: str = "x"):
    return client.post(
        "/api/v1/artifacts",
        headers=TOKEN,
        files={"file": ("x.zip", data or _zip(), "application/zip")},
        data={"name": name, "project_id": project_id},
    )


def test_oversized_content_length_413_without_handler(client, monkeypatch):
    monkeypatch.setenv("MC_ARTIFACT_MAX_MB", "1")
    called = []

    async def boom(*a, **k):
        called.append(1)
        raise AssertionError("handler must not run")

    monkeypatch.setattr("autopilot_platform.platform.api.artifacts.spool_upload", boom)
    big = b"\0" * (1 * MB + MULTIPART_OVERHEAD_BYTES + 1024)
    r = client.post(
        "/api/v1/artifacts",
        headers=TOKEN,
        files={"file": ("x.zip", big, "application/zip")},
        data={"project_id": "p1"},
    )
    assert r.status_code == 413
    assert not called


def test_route_limits_resolution(monkeypatch):
    monkeypatch.setenv("MC_ARTIFACT_MAX_MB", "0")
    assert resolve_body_limit("/api/v1/artifacts", "POST") == 0  # unlimited -> skipped
    monkeypatch.setenv("MC_ARTIFACT_MAX_MB", "2")
    assert resolve_body_limit("/api/v1/artifacts", "POST") == 2 * MB + MULTIPART_OVERHEAD_BYTES
    assert resolve_body_limit("/api/v1/artifacts", "GET") == 0
    assert resolve_body_limit("/api/v1/projects", "POST") == 0
    monkeypatch.setenv("MC_APP_BUILD_MAX_MB", "3")
    assert resolve_body_limit("/api/v1/app-builds", "POST") == 3 * MB + MULTIPART_OVERHEAD_BYTES
    monkeypatch.setenv("MC_JOB_REPORT_MAX_MB", "4")
    assert resolve_body_limit("/api/v1/jobs/j1/report", "POST") == 4 * MB + MULTIPART_OVERHEAD_BYTES
    assert resolve_body_limit("/api/v1/jobs/j1/logs", "POST") == 0


def test_chunked_body_over_limit_aborted(monkeypatch):
    monkeypatch.setenv("MC_ARTIFACT_MAX_MB", "1")
    app_calls: list[str] = []

    async def inner(scope, receive, send):
        app_calls.append("start")
        while True:
            msg = await receive()
            if msg["type"] != "http.request":
                break
            if not msg.get("more_body"):
                break
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    mw = BodyLimitMiddleware(inner)
    chunk = b"x" * MB
    queue = [
        {"type": "http.request", "body": chunk, "more_body": True} for _ in range(5)
    ]
    consumed = {"n": 0}

    async def receive():
        consumed["n"] += 1
        if queue:
            return queue.pop(0)
        return {"type": "http.disconnect"}

    sent: list[dict] = []

    async def send(message):
        sent.append(message)

    scope = {"type": "http", "method": "POST", "path": "/api/v1/artifacts", "headers": []}
    asyncio.run(mw(scope, receive, send))
    statuses = [m["status"] for m in sent if m["type"] == "http.response.start"]
    assert statuses == [413]  # inner's later 200 is dropped
    assert consumed["n"] <= 3  # aborted well before draining 5 MB


def test_content_length_header_rejected_without_calling_app(monkeypatch):
    monkeypatch.setenv("MC_ARTIFACT_MAX_MB", "1")
    called = []

    async def inner(scope, receive, send):
        called.append(1)

    sent: list[dict] = []

    async def send(message):
        sent.append(message)

    async def receive():
        raise AssertionError("body must not be read")

    scope = {
        "type": "http",
        "method": "POST",
        "path": "/api/v1/artifacts",
        "headers": [(b"content-length", str(50 * MB).encode())],
    }
    asyncio.run(BodyLimitMiddleware(inner)(scope, receive, send))
    assert not called
    assert sent[0]["status"] == 413


def test_non_member_forbidden_before_spool(client, monkeypatch):
    from autopilot_platform.platform.tenancy import projects as proj

    def deny(db, auth, project_id):
        raise PermissionError("no write")

    spooled = []

    async def spy(*a, **k):
        spooled.append(1)
        raise AssertionError("spool must not run before authorisation")

    monkeypatch.setattr(proj, "assert_can_write_project", deny)
    monkeypatch.setattr("autopilot_platform.platform.api.artifacts.spool_upload", spy)
    r = _upload(client)
    assert r.status_code == 403
    assert not spooled


def test_project_quota_count(client, monkeypatch):
    assert _upload(client, _zip(b"a: 1\n"), name="n1").status_code == 200  # unlimited by default
    assert _upload(client, _zip(b"a: 2\n"), name="n2").status_code == 200
    monkeypatch.setenv("MC_ARTIFACT_PROJECT_MAX_COUNT", "2")
    r = _upload(client, _zip(b"a: 3\n"), name="n3")
    assert r.status_code == 413
    # other project unaffected
    assert _upload(client, _zip(b"a: 4\n"), project_id="p2", name="n4").status_code == 200


def test_project_quota_size(client, monkeypatch):
    monkeypatch.setenv("MC_ARTIFACT_PROJECT_MAX_MB", "1")
    assert _upload(client, _zip(b"a: 1\n"), name="s1").status_code == 200
    big = zipfile.ZipInfo("demo/big.bin")
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_STORED) as zf:
        zf.writestr(big, os.urandom(MB))
    r = _upload(client, buf.getvalue(), name="s2")
    assert r.status_code == 413


def test_extraction_clash_is_4xx(client):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("demo/a", b"file")
        zf.writestr("demo/a/b.txt", b"nested")
    r = _upload(client, buf.getvalue(), name="clash")
    assert 400 <= r.status_code < 500


def test_extraction_oserror_mapped(client, monkeypatch):
    from autopilot_platform.platform.artifacts import users_artifacts as ua

    def clash(*a, **k):
        raise FileExistsError("clash")

    monkeypatch.setattr(ua, "save_artifact_zip", clash)
    assert _upload(client).status_code == 422
