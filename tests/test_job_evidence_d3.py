"""D3：evidence.zip 上传与安全路径解析。"""

from __future__ import annotations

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

from autopilot_platform.platform.app import create_app
from autopilot_platform.platform.core.db import reset_engine


TOKEN = {"X-API-Token": "runner-global-token"}


def test_stage_evidence_keeps_legacy_bundle(tmp_path):
    from autopilot_platform.platform.services.reports import storage

    old = tmp_path / "evidence"
    old.mkdir()
    (old / "old.png").write_bytes(b"original-image")
    bundle = io.BytesIO()
    with zipfile.ZipFile(bundle, "w") as zf:
        zf.writestr("reports/evidence/new.png", b"new-image")

    with pytest.raises(ValueError, match="无效的证据压缩包"):
        storage._stage_evidence(tmp_path, b"incomplete archive")
    assert storage._legacy_evidence_root(tmp_path) == old
    assert (old / "old.png").read_bytes() == b"original-image"
    assert sorted(path.name for path in tmp_path.iterdir()) == ["evidence"]

    staged = storage._stage_evidence(tmp_path, bundle.getvalue())
    assert (staged / "new.png").read_bytes() == b"new-image"
    assert not (staged / "old.png").exists()
    assert (old / "old.png").read_bytes() == b"original-image"


@pytest.fixture()
def client(tmp_path, monkeypatch):
    db_path = tmp_path / "ev.db"
    url = f"sqlite:///{db_path.as_posix()}"
    monkeypatch.setenv("MC_ARTIFACTS_DIR", str(tmp_path / "artifacts"))
    monkeypatch.setenv("MC_APP_BUILDS_DIR", str(tmp_path / "app_builds"))
    monkeypatch.setenv("MC_ADMIN_USER", "admin")
    monkeypatch.setenv("MC_ADMIN_PASSWORD", "admin")
    monkeypatch.setenv("MC_SCHEDULE_ENABLED", "0")
    monkeypatch.setenv("MC_RUNTIME_CONFIG", str(tmp_path / "mc_runtime_config.json"))
    monkeypatch.setenv("MC_JOB_LOGS_DIR", str(tmp_path / "job_logs"))
    monkeypatch.setenv("MC_REPORTS_DIR", str(tmp_path / "reports"))
    monkeypatch.setenv("MC_API_TOKEN", "runner-global-token")
    monkeypatch.setenv("MC_ADMIN_API_TOKEN", "admin-ops-token")
    monkeypatch.delenv("MC_ENV", raising=False)
    reset_engine()
    from autopilot_platform.platform.ops.runtime_config import reload_runtime_config

    reload_runtime_config()
    app = create_app(database_url=url)
    with TestClient(app) as c:
        yield c
    reset_engine()
    reload_runtime_config()


def _ah(client: TestClient) -> dict:
    login = client.post(
        "/api/v1/auth/login", json={"username": "admin", "password": "admin"}
    ).json()
    return {"Authorization": f"Bearer {login['access_token']}"}


def _register_runner(client: TestClient, runner_id: str, platform: str) -> None:
    registered = client.post(
        "/api/v1/runners/register",
        headers=TOKEN,
        json={"runner_id": runner_id, "hostname": runner_id, "capabilities": [platform]},
    )
    assert registered.status_code == 200, registered.text
    heartbeat = client.post(
        "/api/v1/runners/heartbeat",
        headers=TOKEN,
        json={"runner_id": runner_id, "inventory": [], "devices": []},
    )
    assert heartbeat.status_code == 200, heartbeat.text


def test_upload_and_get_evidence(client: TestClient, monkeypatch):
    ah = _ah(client)
    _register_runner(client, "r-ev", "web")
    created = client.post(
        "/api/v1/jobs",
        headers=ah,
        json={ "project_id": "p-mc",
            "name": "ev",
            "project_dir": "/tmp/ev",
            "platform": "web",
            "preferred_runner_id": "r-ev",
        },
    )
    assert created.status_code == 200, created.text
    job = created.json()
    claimed = client.post(
        "/api/v1/jobs/claim?runner_id=r-ev", headers=TOKEN
    )
    assert claimed.status_code == 200, claimed.text
    assert claimed.json()["id"] == job["id"]

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("reports/evidence/c1/s1/screenshot.png", b"\x89PNGFAKE")
    buf.seek(0)
    up = client.post(
        f"/api/v1/jobs/{job['id']}/report?runner_id=r-ev",
        headers=TOKEN,
        files={"file": ("evidence.zip", buf.getvalue(), "application/zip")},
    )
    assert up.status_code == 200, up.text

    got = client.get(
        f"/api/v1/jobs/{job['id']}/evidence/c1/s1/screenshot.png",
        headers=ah,
    )
    assert got.status_code == 200
    assert got.content.startswith(b"\x89PNG")
    assert "image/png" in (got.headers.get("content-type") or "")

    from autopilot_platform.platform.services.reports import storage

    def deny_publish(_directory, _archive):
        raise PermissionError("file is held open by another Windows process")

    monkeypatch.setattr(storage, "_stage_evidence", deny_publish)
    busy = client.post(
        f"/api/v1/jobs/{job['id']}/report?runner_id=r-ev",
        headers=TOKEN,
        files={"file": ("evidence.zip", buf.getvalue(), "application/zip")},
    )
    assert busy.status_code == 503
    still_available = client.get(
        f"/api/v1/jobs/{job['id']}/evidence/c1/s1/screenshot.png",
        headers=ah,
    )
    assert still_available.content == got.content

    # 路径穿越拒绝
    bad = client.get(
        f"/api/v1/jobs/{job['id']}/evidence/../result.json",
        headers=ah,
    )
    assert bad.status_code == 404


def test_requeue_detaches_old_result_and_evidence(client: TestClient):
    ah = _ah(client)
    rid = "r-ev-requeue"
    _register_runner(client, rid, "web")
    create = client.post(
        "/api/v1/jobs", headers=ah,
        json={"project_id": "p-mc", "name": "retry", "platform": "web", "project_dir": "/tmp/ev"},
    )
    assert create.status_code == 200, create.text
    jid = create.json()["id"]
    claim_url = f"/api/v1/jobs/claim?runner_id={rid}"
    job_url = f"/api/v1/jobs/{jid}"
    first = client.post(claim_url, headers=TOKEN).json()

    def upload(filename, data, claim):
        return client.post(
            f"{job_url}/report", headers=TOKEN,
            params={"runner_id": rid, "claimed_at": claim["claimed_at"]},
            files={"file": (filename, data)},
        )

    result = b'{"suite":{"passed":1,"total":1},"cases":[]}'
    assert upload("result.json", result, first).status_code == 200
    bad = upload("result.json", b'{"suite":{"passed":"broken"}}', first)
    assert bad.status_code == 400
    assert client.get(f"{job_url}/result", headers=ah).content == result

    bundle = io.BytesIO()
    with zipfile.ZipFile(bundle, "w") as zf:
        zf.writestr("evidence/old.png", b"old")
    assert upload("evidence.zip", bundle.getvalue(), first).status_code == 200
    assert client.get(f"{job_url}/evidence/old.png", headers=ah).status_code == 200

    requeued = client.post(
        f"{job_url}/complete", headers=TOKEN,
        params={"runner_id": rid, "claimed_at": first["claimed_at"]},
        json={"status": "failed", "error": "device_offline: retry"},
    )
    assert requeued.json()["status"] == "pending"
    second = client.post(claim_url, headers=TOKEN).json()
    assert second["id"] == jid
    assert first["claimed_at"] != second["claimed_at"]
    assert upload("report.html", b"<html>retry</html>", second).status_code == 200
    assert client.get(f"{job_url}/result", headers=ah).status_code == 404
    assert client.get(f"{job_url}/evidence/old.png", headers=ah).status_code == 404


def test_evidence_list_and_mp4_mime(client: TestClient):
    ah = _ah(client)
    _register_runner(client, "r-ev2", "android")
    created = client.post(
        "/api/v1/jobs",
        headers=ah,
        json={ "project_id": "p-mc",
            "name": "ev-mp4",
            "project_dir": "/tmp/ev-mp4",
            "platform": "android",
            "preferred_runner_id": "r-ev2",
        },
    )
    assert created.status_code == 200, created.text
    job = created.json()
    claimed = client.post(
        "/api/v1/jobs/claim?runner_id=r-ev2", headers=TOKEN
    )
    assert claimed.status_code == 200, claimed.text
    assert claimed.json()["id"] == job["id"]

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("reports/evidence/screen_record_demo.mp4", b"\x00\x00\x00\x18ftypmp42")
        zf.writestr("reports/evidence/c1/s1/screenshot.png", b"\x89PNGFAKE")
    buf.seek(0)
    up = client.post(
        f"/api/v1/jobs/{job['id']}/report?runner_id=r-ev2",
        headers=TOKEN,
        files={"file": ("evidence.zip", buf.getvalue(), "application/zip")},
    )
    assert up.status_code == 200, up.text

    listed = client.get(f"/api/v1/jobs/{job['id']}/evidence", headers=ah)
    assert listed.status_code == 200, listed.text
    body = listed.json()
    paths = {f["path"] for f in body.get("files") or []}
    kinds = {f["path"]: f.get("kind") for f in body.get("files") or []}
    assert "screen_record_demo.mp4" in paths
    assert kinds.get("screen_record_demo.mp4") == "video"
    assert "c1/s1/screenshot.png" in paths

    vid = client.get(
        f"/api/v1/jobs/{job['id']}/evidence/screen_record_demo.mp4",
        headers=ah,
    )
    assert vid.status_code == 200
    assert "video/mp4" in (vid.headers.get("content-type") or "")
    assert vid.content.startswith(b"\x00\x00\x00\x18ftyp")
