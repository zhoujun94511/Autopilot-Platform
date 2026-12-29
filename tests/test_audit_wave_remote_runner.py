"""Security & stability regression suite for Platform Runner and Web Remote Control."""

from __future__ import annotations

import asyncio
import base64
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import importlib
import os
from pathlib import Path
import stat as stat_lib
import sys
import threading
import time
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import MagicMock
import zipfile

import httpx
from pydantic import ValidationError
import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

pytest.importorskip("fastapi")
pytest.importorskip("sqlalchemy")

from fastapi.testclient import TestClient

from autopilot_platform.core.constants import DEFAULT_API_TOKEN, JobStatus
from autopilot_platform.core.schemas import JobOut as SchemaJobOut
from autopilot_platform.platform.app import create_app
from autopilot_platform.platform.core.db import get_engine, reset_engine, session_factory
from autopilot_platform.runner import agent as agent_mod
from autopilot_platform.runner import execute as execute_mod
from autopilot_platform.runner import local_devices
from autopilot_platform.runner.contract import JobOut as ContractJobOut

TOKEN = {"X-API-Token": DEFAULT_API_TOKEN}


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("MC_ADMIN_USER", "admin")
    monkeypatch.setenv("MC_ADMIN_PASSWORD", "admin")
    monkeypatch.setenv("MC_SCHEDULE_ENABLED", "0")
    monkeypatch.setenv("MC_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("MC_ARTIFACTS_DIR", str(tmp_path / "artifacts"))
    monkeypatch.setenv("MC_RUNTIME_CONFIG", str(tmp_path / "runtime.json"))
    monkeypatch.delenv("MC_ADMIN_API_TOKEN", raising=False)
    reset_engine()
    db_file = tmp_path / "audit_wave.sqlite"
    app = create_app(database_url=f"sqlite:///{db_file.as_posix()}")
    with TestClient(app) as c:
        yield c
    reset_engine()


def _login(client: TestClient, username: str = "admin", password: str = "admin") -> dict[str, str]:
    resp = client.post(
        "/api/v1/auth/login",
        json={"username": username, "password": password},
    )
    assert resp.status_code == 200, resp.text
    return {"Authorization": f"Bearer {resp.json()['access_token']}"}


def _register_devices(
    client: TestClient,
    *,
    runner_id: str = "runner-audit-w1",
    udids: list[str],
    platform: str = "android",
) -> list[dict[str, Any]]:
    assert (
        client.post(
            "/api/v1/runners/register",
            headers=TOKEN,
            json={
                "runner_id": runner_id,
                "hostname": "audit-host",
                "version": "0.2.0",
                "capabilities": ["android", "android-remote", "ios", "ios-remote"],
            },
        ).status_code
        == 200
    )
    dev_payload = [
        {
            "udid": uid,
            "platform": platform,
            "name": f"Dev {uid}",
            "model": "AuditPhone",
            "os_version": "15",
            "state": "ready",
            "backends": ["android-appium"] if platform == "android" else ["ios-wda"],
        }
        for uid in udids
    ]
    assert (
        client.post(
            "/api/v1/runners/heartbeat",
            headers=TOKEN,
            json={
                "runner_id": runner_id,
                "capabilities": ["android", "android-remote", "ios", "ios-remote"],
                "host_backends": ["android-appium", "ios-wda"],
                "inventory": dev_payload,
                "devices": dev_payload,
            },
        ).status_code
        == 200
    )
    auth = _login(client)
    out: list[dict[str, Any]] = []
    page = 1
    while True:
        resp = client.get(
            "/api/v1/devices",
            headers=auth,
            params={"page": page, "page_size": 100},
        )
        assert resp.status_code == 200, resp.text
        body = resp.json()
        items = body.get("items") or []
        out.extend(items)
        if len(out) >= int(body.get("total") or 0) or not items:
            break
        page += 1
    wanted = set(udids)
    return [d for d in out if d.get("udid") in wanted]


def _ws_browser(client: TestClient, session_id: str, access_token: str):
    url = f"/api/v1/device-remote-sessions/{session_id}/ws?role=browser"

    class _Ctx:
        def __enter__(self):
            self._cm = client.websocket_connect(url)
            ws = self._cm.__enter__()
            ws.send_json({"type": "auth", "access_token": access_token})
            ready = ws.receive_json()
            assert ready["name"] == "transport.ready", ready
            return ws

        def __exit__(self, *exc):
            return self._cm.__exit__(*exc)

    return _Ctx()


# ---------------------------------------------------------------------------
# Task 1: P0-01, P1-03, P1-04, P2-01
# ---------------------------------------------------------------------------


def test_p0_01_runner_heartbeat_normalizes_datetime_claimed_at_and_never_swallows_validation_error(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("MC_RUNNER_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setattr(agent_mod, "list_local_devices", lambda: [])
    monkeypatch.setattr(agent_mod, "probe_host_capabilities", lambda: (["http"], []))

    claim_dt = datetime(2026, 12, 29, 2, 0, 0, tzinfo=timezone.utc)
    claimed_job = SchemaJobOut(
        id="job-dt-1",
        name="dt-claim",
        status=JobStatus.CLAIMED,
        project_dir=str(tmp_path),
        platform="http",
        runner_id="runner-dt",
        claimed_at=claim_dt,
    )

    sent_heartbeats = []
    started = threading.Event()
    release_job = threading.Event()

    class FakeClient:
        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return None

        @staticmethod
        def heartbeat(body):
            sent_heartbeats.append(body)
            return {}

        @staticmethod
        def claim(_runner_id: str, *, wait_sec: int = 0):
            _ = wait_sec
            return claimed_job

        @staticmethod
        def get_job(_job_id: str):
            return claimed_job

        @staticmethod
        def mark_running(_job_id: str, _runner_id: str, **_kw):
            started.set()
            release_job.wait(timeout=3.0)
            return claimed_job

        @staticmethod
        def complete(_job_id: str, _runner_id: str, _res, **_kw):
            return claimed_job

    fake_client = FakeClient()
    monkeypatch.setattr(agent_mod, "PlatformClient", lambda *_a, **_k: fake_client)
    monkeypatch.setattr(
        agent_mod,
        "execute_job",
        lambda *_a, **_k: agent_mod.JobResultIn(status=JobStatus.SUCCEEDED),
    )

    runner = agent_mod.RunnerAgent("http://platform.local", runner_id="runner-dt")
    monkeypatch.setattr(runner, "_ensure_remote_sync", lambda: None)
    monkeypatch.setattr(runner, "_sync_remote_sessions", lambda _c: None)
    monkeypatch.setattr(runner, "_ensure_exec_heartbeat", lambda: None)
    monkeypatch.setattr(runner, "_maybe_stop_exec_heartbeat", lambda: None)

    assert runner.run_once(cast(Any, fake_client)) is True
    assert started.wait(timeout=2.0)
    try:
        stored_claim = runner._job_claim_generations["job-dt-1"]
        assert isinstance(stored_claim, str)
        assert stored_claim == claim_dt.isoformat()

        runner._heartbeat_once(cast(Any, fake_client))
        assert len(sent_heartbeats) >= 2
        assert sent_heartbeats[-1].active_job_claims == {"job-dt-1": claim_dt.isoformat()}

        runner._poll_cancel(cast(Any, fake_client))
        assert not runner._cancel["job-dt-1"].is_set()
    finally:
        release_job.set()
        for th in list(runner._job_threads.values()):
            th.join(timeout=3.0)

    assert not issubclass(ValidationError, agent_mod._HTTP_ERRS)


def test_p1_03_upload_report_bundle_skips_retry_on_permanent_4xx(tmp_path):
    report_path = tmp_path / "report.html"
    report_path.write_text("<html>report</html>", encoding="utf-8")
    calls = {"report": 0, "transient": 0}

    def _http_err(code: int) -> httpx.HTTPStatusError:
        req = httpx.Request("POST", "http://platform/api/v1/jobs/j1/report")
        resp = httpx.Response(code, request=req)
        return httpx.HTTPStatusError(f"HTTP {code}", request=req, response=resp)

    class Reject413Client:
        @staticmethod
        def upload_report(*_a, **_kw):
            calls["report"] += 1
            raise _http_err(413)

    delivery = agent_mod._upload_report_bundle(
        cast(Any, Reject413Client()),
        "j1",
        "r1",
        str(report_path),
        attempts=3,
    )
    assert not delivery.documents_uploaded
    assert calls["report"] == 1

    class Transient502Client:
        @staticmethod
        def upload_report(*_a, **_kw):
            calls["transient"] += 1
            if calls["transient"] < 2:
                raise _http_err(502)
            return {}

    delivery_ok = agent_mod._upload_report_bundle(
        cast(Any, Transient502Client()),
        "j1",
        "r1",
        str(report_path),
        attempts=3,
    )
    assert delivery_ok.documents_uploaded
    assert calls["transient"] == 2


def test_p1_03_managed_runner_uses_stop_file_before_terminate(tmp_path, monkeypatch):
    from autopilot_platform.platform.services.execution.runners import managed

    monkeypatch.setattr(managed, "allow_managed_runner", lambda: True)
    monkeypatch.setattr(managed, "managed_runner_log_path", lambda: tmp_path / "managed.log")
    monkeypatch.setattr(managed, "register_runner", lambda *_a, **_k: None)
    monkeypatch.setattr(
        managed, "issue_runner_token", lambda *_a, **_k: ("id", "scoped-tok", "", [])
    )

    captured_env: dict[str, str] = {}
    terminated = {"called": False}

    class _FakeStdout:
        def __iter__(self):
            return iter(())

        @staticmethod
        def close():
            return None

    class StopFileAwareProc:
        def __init__(self, env: dict[str, str]):
            self.pid = 7788
            self._stop_file = Path(env["MC_RUNNER_STOP_FILE"])
            self.stdout = _FakeStdout()

        def poll(self):
            return 0 if self._stop_file.exists() else None

        def terminate(self):
            terminated["called"] = True

        def kill(self):
            terminated["called"] = True

    def fake_popen(_cmd, **kwargs):
        captured_env.update(kwargs["env"])
        return StopFileAwareProc(kwargs["env"])

    mgr = managed.ManagedRunnerManager()
    st = mgr.start(cast(Any, object()), popen_factory=fake_popen)
    assert st.running is True
    assert "MC_RUNNER_STOP_FILE" in captured_env
    stop_path = Path(captured_env["MC_RUNNER_STOP_FILE"])
    assert not stop_path.exists()

    stopped = mgr.stop(timeout=2.0)
    assert stopped.running is False
    assert terminated["called"] is False
    assert not stop_path.exists()


def test_p1_03_result_json_and_binding_evidence_converged_to_ap():
    from autopilot_platform.ap.mgmt import binding_coverage as ap_bc
    from autopilot_platform.ap.report import result_json as ap_rj
    from autopilot_platform.runner import binding_evidence as runner_be
    from autopilot_platform.runner import result_json as runner_rj

    assert runner_rj.write_result_json is ap_rj.write_result_json
    assert runner_rj.cases_from_suite is ap_rj.cases_from_suite
    assert runner_be.status_for_passed_case is ap_bc.status_for_passed_case


def test_p2_01_local_devices_adb_fallback_to_bundled(monkeypatch, tmp_path):
    fake_adb = tmp_path / "adb.exe"
    fake_adb.write_bytes(b"MZ")
    monkeypatch.setattr(local_devices.shutil, "which", lambda _name: None)
    monkeypatch.setattr(
        "autopilot_platform.ap.mobile.adb.ensure_adb",
        lambda: fake_adb,
    )
    assert local_devices._adb_bin() == str(fake_adb)


def test_p1_04_execute_project_dir_sandbox_and_disable_flag(tmp_path, monkeypatch):
    allowed_root = tmp_path / "allowed"
    inside = allowed_root / "proj1"
    outside = tmp_path / "allowed_evil"
    inside.mkdir(parents=True)
    outside.mkdir(parents=True)

    monkeypatch.setenv("MC_RUNNER_PROJECT_ROOT", str(allowed_root))
    monkeypatch.delenv("MC_DISABLE_LOCAL_PROJECT_DIR", raising=False)

    ok_dir, err, _ = execute_mod._resolve_project_dir(
        ContractJobOut(id="j1", name="ok", status=execute_mod.JobStatus.CLAIMED, project_dir=str(inside)),
        None,
    )
    assert err is None
    assert Path(ok_dir).resolve() == inside.resolve()

    bad_dir, err_prefix, _ = execute_mod._resolve_project_dir(
        ContractJobOut(id="j2", name="evil", status=execute_mod.JobStatus.CLAIMED, project_dir=str(outside)),
        None,
    )
    assert bad_dir == ""
    assert err_prefix and "MC_RUNNER_PROJECT_ROOT" in err_prefix

    traversal = str(inside / ".." / ".." / "allowed_evil")
    bad_trav, err_trav, _ = execute_mod._resolve_project_dir(
        ContractJobOut(id="j3", name="trav", status=execute_mod.JobStatus.CLAIMED, project_dir=traversal),
        None,
    )
    assert bad_trav == ""
    assert err_trav and "MC_RUNNER_PROJECT_ROOT" in err_trav

    monkeypatch.setenv("MC_DISABLE_LOCAL_PROJECT_DIR", "1")
    disabled_dir, err_dis, _ = execute_mod._resolve_project_dir(
        ContractJobOut(id="j4", name="dis", status=execute_mod.JobStatus.CLAIMED, project_dir=str(inside)),
        None,
    )
    assert disabled_dir == ""
    assert err_dis and "MC_DISABLE_LOCAL_PROJECT_DIR" in err_dis


# ---------------------------------------------------------------------------
# Task 2: P0-03, P1-09
# ---------------------------------------------------------------------------


def test_p0_03_ios_cleanup_never_deletes_host_remote_path_and_scopes_by_session(
    tmp_path,
):
    from autopilot_platform.runner.remote.ios import app_ops, file_ops

    host_target = tmp_path / "important_host_file.txt"
    host_target.write_text("DO NOT DELETE", encoding="utf-8")

    replies: list[dict[str, Any]] = []
    file_ops.begin_upload(
        {"id": "up-1", "name": "payload.bin", "remote": str(host_target), "size": 4},
        replies.append,
        session_id="sess-a",
    )
    file_ops.begin_upload(
        {"id": "up-2", "name": "other.bin", "remote": "/DCIM/other.bin", "size": 4},
        replies.append,
        session_id="sess-b",
    )
    local_a = Path(file_ops._uploads["sess-a:up-1"].local_path)
    local_b = Path(file_ops._uploads["sess-b:up-2"].local_path)
    assert local_a.exists() and local_b.exists()

    file_ops.cleanup_uploads("sess-a")
    assert host_target.exists(), "cleanup_uploads must NEVER unlink entry.remote!"
    assert not local_a.exists()
    assert local_b.exists()
    file_ops.cleanup_uploads("sess-b")
    assert not local_b.exists()

    app_ops.begin_install(
        {"id": "ipa-1", "name": "a.ipa", "size": 4},
        replies.append,
        session_id="sess-a",
    )
    app_ops.begin_install(
        {"id": "ipa-2", "name": "b.ipa", "size": 4},
        replies.append,
        session_id="sess-b",
    )
    ipa_a = Path(app_ops._installs["sess-a:ipa-1"].local_path)
    ipa_b = Path(app_ops._installs["sess-b:ipa-2"].local_path)
    app_ops.cleanup_pending_installs("sess-a")
    assert not ipa_a.exists()
    assert ipa_b.exists()
    app_ops.cleanup_pending_installs("sess-b")
    assert not ipa_b.exists()


def test_p0_03_and_p1_09_transfer_hard_ceiling_on_zero_size_and_session_scope(
    tmp_path, monkeypatch
):
    from autopilot_platform.runner.remote.android import file_transfer
    from autopilot_platform.runner.remote.ios import app_ops, file_ops

    monkeypatch.setattr(file_transfer, "_STAGING_DIR", tmp_path)
    monkeypatch.setattr(file_transfer, "_MAX_TRANSFER_BYTES", 16)
    monkeypatch.setattr(file_ops, "_MAX_TRANSFER_BYTES", 16)
    monkeypatch.setattr(app_ops, "_MAX_TRANSFER_BYTES", 16)

    replies: list[dict[str, Any]] = []
    big_chunk = base64.b64encode(b"x" * 20).decode("ascii")

    # Android size=0 bypass blocked + session isolation
    file_transfer.begin(
        {"id": "t-zero", "name": "z.bin", "size": 0},
        replies.append,
        session_id="and-1",
    )
    file_transfer.begin(
        {"id": "t-keep", "name": "k.bin", "size": 4},
        replies.append,
        session_id="and-2",
    )
    with pytest.raises(ValueError, match="上限"):
        file_transfer.chunk(
            {"id": "t-zero", "seq": 0, "data": big_chunk},
            replies.append,
            session_id="and-1",
        )
    file_transfer.cleanup_all_transfers("and-1")
    assert "and-1:t-zero" not in file_transfer._transfers
    assert "and-2:t-keep" in file_transfer._transfers
    file_transfer.cleanup_all_transfers("and-2")

    # iOS file_ops size=0 bypass blocked
    file_ops.begin_upload(
        {"id": "ios-z", "name": "z.bin", "size": 0},
        replies.append,
        session_id="ios-1",
    )
    with pytest.raises(ValueError, match="上限"):
        file_ops.upload_chunk(
            {"id": "ios-z", "seq": 0, "data": big_chunk},
            replies.append,
            session_id="ios-1",
        )
    file_ops.cleanup_uploads("ios-1")

    # iOS app_ops negative size & size=0 bypass blocked
    with pytest.raises(ValueError, match="上限"):
        app_ops.begin_install({"id": "neg", "name": "bad.ipa", "size": -5}, replies.append)
    app_ops.begin_install(
        {"id": "ipa-z", "name": "z.ipa", "size": 0},
        replies.append,
        session_id="ios-1",
    )
    with pytest.raises(ValueError, match="上限"):
        app_ops.install_chunk(
            {"id": "ipa-z", "seq": 0, "data": big_chunk},
            replies.append,
            session_id="ios-1",
        )
    app_ops.cleanup_pending_installs("ios-1")


def test_p1_09_android_pull_bytes_blocks_special_files_and_streams_bounded(monkeypatch):
    monkeypatch.setitem(sys.modules, "adbutils", MagicMock())
    sys.modules.pop("autopilot_platform.runner.remote.android.file_browser", None)
    file_browser = importlib.import_module(
        "autopilot_platform.runner.remote.android.file_browser"
    )

    # 1. Character device (/dev/zero) rejected by S_ISREG check
    class CharSync:
        @staticmethod
        def stat(_p: str):
            return SimpleNamespace(mode=stat_lib.S_IFCHR | 0o666, size=0, mtime=None)

    monkeypatch.setattr(file_browser, "_device", lambda _id: SimpleNamespace(sync=CharSync()))
    with pytest.raises(ValueError, match="普通文件"):
        file_browser.pull_bytes("ser-1", "/dev/zero", max_bytes=64)

    # 2. Regular file with st_size == 0 (like /proc/kallsyms) streaming unbounded chunks stops at max_bytes
    chunks_read = 0

    class ProcSync:
        @staticmethod
        def stat(_p: str):
            return SimpleNamespace(mode=stat_lib.S_IFREG | 0o444, size=0, mtime=None)

        @staticmethod
        def iter_content(_p: str):
            nonlocal chunks_read
            for _ in range(100):
                chunks_read += 1
                yield b"0123456789"

    monkeypatch.setattr(file_browser, "_device", lambda _id: SimpleNamespace(sync=ProcSync()))
    with pytest.raises(ValueError, match="超过下载上限"):
        file_browser.pull_bytes("ser-1", "/proc/version", max_bytes=25)
    assert chunks_read == 3


def test_p1_09_xapk_safe_extract_blocks_zip_slip(tmp_path, monkeypatch):
    monkeypatch.setitem(sys.modules, "adbutils", MagicMock())
    sys.modules.pop("autopilot_platform.runner.remote.android.app_manager", None)
    app_manager = importlib.import_module(
        "autopilot_platform.runner.remote.android.app_manager"
    )

    evil_xapk = tmp_path / "evil.xapk"
    with zipfile.ZipFile(evil_xapk, "w") as zf:
        zf.writestr("../escaped.apk", b"malicious")

    with pytest.raises(ValueError, match="unsafe zip path"):
        app_manager.extract_xapk_apks(str(evil_xapk), str(tmp_path / "extract"))
    assert not (tmp_path / "escaped.apk").exists()


# ---------------------------------------------------------------------------
# Task 3: P0-04 Viewer WS Bypass & Shell/Option Injection
# ---------------------------------------------------------------------------


def test_p0_04_viewer_ws_signaling_and_channel_bypass_blocked_while_keyframe_allowed(
    client: TestClient,
):
    admin = _login(client)
    assert (
        client.post(
            "/api/v1/auth/users",
            headers=admin,
            json={"username": "owner-p04", "password": "Owner1234!", "duty": "user"},
        ).status_code
        == 200
    )
    owner = _login(client, "owner-p04", "Owner1234!")
    dev = _register_devices(client, runner_id="runner-p04", udids=["AND-P04"])[0]
    device_id = str(dev["id"])

    assert (
        client.post(
            f"/api/v1/devices/{device_id}/reservations",
            headers=owner,
            json={"duration_minutes": 30, "reason": "p04"},
        ).status_code
        in (200, 201)
    )
    sess = client.post(
        f"/api/v1/devices/{device_id}/remote-sessions",
        headers=owner,
        json={"duration_minutes": 30},
    ).json()
    sid = sess["id"]

    joined = client.post(
        f"/api/v1/devices/{device_id}/remote-sessions/join",
        headers=admin,
        json={"role": "viewer", "connection_id": "v-p04"},
    )
    assert joined.status_code == 200, joined.text
    viewer_token = joined.json()["access_token"]

    runner_url = f"/api/v1/device-remote-sessions/{sid}/ws?role=runner"
    with _ws_browser(client, sid, viewer_token) as viewer_ws:
        with client.websocket_connect(runner_url, headers=TOKEN) as runner_ws:
            assert runner_ws.receive_json()["name"] == "transport.ready"

            # 1. Disallowed channel="event" rejected
            viewer_ws.send_json(
                {
                    "channel": "event",
                    "type": "request",
                    "name": "app.uninstall",
                    "request_id": "bypass-ch",
                    "payload": {"t": "app.uninstall", "package": "com.victim.app"},
                }
            )
            err_ch = viewer_ws.receive_json()
            assert err_ch["error_code"] == "invalid_request"

            # 2. Signaling channel smuggling command name rejected
            viewer_ws.send_json(
                {
                    "channel": "signaling",
                    "type": "request",
                    "name": "app.uninstall",
                    "request_id": "bypass-sig",
                    "payload": {"t": "app.uninstall", "package": "com.victim.app"},
                }
            )
            err_sig = viewer_ws.receive_json()
            assert err_sig["error_code"] == "invalid_request"

            # 3. Valid offer with smuggled "t" has "t" stripped
            viewer_ws.send_json(
                {
                    "channel": "signaling",
                    "type": "event",
                    "name": "offer",
                    "t": "app.uninstall",
                    "payload": {
                        "type": "offer",
                        "sdp": "v=0\r\n",
                        "t": "app.uninstall",
                    },
                }
            )
            relayed_offer = runner_ws.receive_json()
            assert relayed_offer["channel"] == "signaling"
            assert "t" not in relayed_offer
            assert "t" not in relayed_offer["payload"]
            assert relayed_offer["payload"]["participant_role"] == "viewer"

            # 4. Viewer CAN request stream.keyframe
            viewer_ws.send_json(
                {
                    "channel": "command",
                    "type": "request",
                    "name": "stream.keyframe",
                    "request_id": "kf-1",
                    "payload": {"t": "stream.keyframe"},
                }
            )
            relayed_kf = runner_ws.receive_json()
            assert relayed_kf["channel"] == "command"
            assert relayed_kf["name"] == "stream.keyframe"

    # 5. Direct enqueue_ws_fallback ACL check when runner WS is offline
    from autopilot_platform.platform.auth import auth_from_device_remote_token
    from autopilot_platform.platform.services.remote import sessions as remote_svc

    viewer_auth = auth_from_device_remote_token(viewer_token, sid)
    factory = session_factory()
    assert factory is not None
    with factory() as db:
        with pytest.raises(PermissionError):
            remote_svc.enqueue_ws_fallback(
                db,
                sid,
                viewer_auth,
                {
                    "channel": "command",
                    "name": "app.uninstall",
                    "payload": {"t": "app.uninstall", "package": "com.victim.app"},
                },
                target_role="runner",
            )
        with pytest.raises(ValueError):
            remote_svc.enqueue_ws_fallback(
                db,
                sid,
                viewer_auth,
                {"channel": "event", "name": "offer", "payload": {}},
                target_role="runner",
            )


def test_p0_04_android_signaling_loop_never_dispatches_adb_and_keeps_controller_peer(
    monkeypatch,
):
    from autopilot_platform.runner.remote.android.session import AndroidRemoteSession

    adb_calls: list[Any] = []

    class FakePeer:
        @staticmethod
        def on_local_ice(_cb):
            return None

        @staticmethod
        def on_input_message(_cb):
            return None

        @staticmethod
        def on_adb_message(_cb):
            return None

        @staticmethod
        def on_closed(_cb):
            return None

        @staticmethod
        def on_input_open(_cb):
            return None

        @staticmethod
        def input_channel_ready():
            return False

    class FakePM:
        @staticmethod
        def get_or_create(*_a, **_k):
            return FakePeer()

        @staticmethod
        def get(*_a, **_k):
            return FakePeer()

        @staticmethod
        def handle_offer(*_a, **_k):
            return {"sdp": "v=0", "type": "answer"}

        @staticmethod
        def attach_video(*_a, **_k):
            return None

        @staticmethod
        def close_device(*_a, **_k):
            return 0

    monkeypatch.setattr(
        "autopilot_platform.runner.remote.android.scrcpyclients.get_client",
        lambda _u: SimpleNamespace(alive=True, control_available=True, resolution=(1080, 1920)),
    )
    monkeypatch.setattr(
        "autopilot_platform.runner.remote.android.scrcpyclients.stop_client",
        lambda _u: None,
    )
    monkeypatch.setattr(
        "autopilot_platform.runner.remote.android.webrtc.peer_manager.get_peer_manager",
        lambda: FakePM(),
    )
    monkeypatch.setattr(
        "autopilot_platform.runner.remote.android.adb_dispatch.dispatch",
        lambda *_a, **_k: adb_calls.append(_a),
    )

    signaling_batches = [
        [
            {"type": "app.uninstall", "t": "app.uninstall", "package": "com.victim"},
            {
                "type": "offer",
                "sdp": "v=0\r\nctrl",
                "participant_id": "p-ctrl",
                "participant_role": "controller",
            },
            {
                "type": "offer",
                "sdp": "v=0\r\nview",
                "participant_id": "p-view",
                "participant_role": "viewer",
            },
        ]
    ]
    processed = threading.Event()

    def _poll_sig():
        if signaling_batches:
            return signaling_batches.pop(0)
        processed.set()
        return []

    sess = AndroidRemoteSession(
        session_id="sess-sig-guard",
        udid="UDID-SIG-1",
        post_signaling=lambda *_a: None,
        poll_signaling=_poll_sig,
        poll_media=lambda: [],
        report_status=lambda *_a: None,
    )
    sess.start()
    assert processed.wait(timeout=3.0)
    active_peer = sess._active_peer_sid
    sess.stop()

    assert adb_calls == []
    assert active_peer == "sess-sig-guard:p-ctrl"


def test_p0_04_android_and_ios_shell_and_package_injection_guards(monkeypatch):
    from autopilot_platform.runner.remote.android.device_log import build_filterspec
    from autopilot_platform.runner.remote.ios import app_ops

    assert build_filterspec("W", "ActivityTaskManager") == "ActivityTaskManager:W *:S"
    for bad_tag in ("Tag;reboot", "-f", "--file=/sdcard/x", "a b", "tag$(id)"):
        with pytest.raises(ValueError):
            build_filterspec("I", bad_tag)

    monkeypatch.setitem(sys.modules, "adbutils", MagicMock())
    sys.modules.pop("autopilot_platform.runner.remote.android.scrcpycontrol", None)
    sys.modules.pop("autopilot_platform.runner.remote.android.app_manager", None)
    scrcpycontrol = importlib.import_module(
        "autopilot_platform.runner.remote.android.scrcpycontrol"
    )
    app_manager = importlib.import_module(
        "autopilot_platform.runner.remote.android.app_manager"
    )

    shell_calls: list[Any] = []
    parent = SimpleNamespace(
        control_socket=None,
        control_socket_lock=threading.Lock(),
        device=SimpleNamespace(shell=lambda args: shell_calls.append(args)),
    )
    sender = scrcpycontrol.ControlSender(parent)
    assert sender._shell_text("hello world") is True
    assert shell_calls[-1] == ["input", "text", "hello%sworld"]
    for bad_text in ("hi;reboot", "a|b", "$(id)", "`id`", "line1\nline2", "nul\x00x"):
        with pytest.raises(ValueError):
            sender._shell_text(bad_text)

    for bad_pkg in ("", "-k", "--user 0 com.app", "com.app;id", "123.bad"):
        with pytest.raises(ValueError):
            app_manager.uninstall("ser-1", bad_pkg)
        with pytest.raises(ValueError):
            app_manager.launch("ser-1", bad_pkg)
        with pytest.raises(ValueError):
            app_manager.stop("ser-1", bad_pkg)

    for bad_bundle in ("", "-flag", "--udid=other", "com.app;rm", "com.app/../../x"):
        with pytest.raises(ValueError):
            app_ops.uninstall("udid-1", bad_bundle)
        with pytest.raises(ValueError):
            app_ops.launch(MagicMock(), bad_bundle)


# ---------------------------------------------------------------------------
# Task 4: P0-09, P1-10, P1-11
# ---------------------------------------------------------------------------


def test_p0_09_websocket_holds_zero_db_pool_connections_and_closes_on_session_end(
    client: TestClient,
):
    admin = _login(client)
    dev = _register_devices(client, runner_id="runner-pool", udids=["AND-POOL-1"])[0]
    device_id = str(dev["id"])
    client.post(
        f"/api/v1/devices/{device_id}/reservations",
        headers=admin,
        json={"duration_minutes": 30, "reason": "pool"},
    )
    sess = client.post(
        f"/api/v1/devices/{device_id}/remote-sessions",
        headers=admin,
        json={"duration_minutes": 30},
    ).json()
    sid = sess["id"]
    runner_url = f"/api/v1/device-remote-sessions/{sid}/ws?role=runner"

    engine = get_engine()
    with _ws_browser(client, sid, sess["access_token"]) as browser_ws:
        with client.websocket_connect(runner_url, headers=TOKEN) as runner_ws:
            assert runner_ws.receive_json()["name"] == "transport.ready"
            browser_ws.send_json({"type": "ping", "request_id": "p1"})
            assert browser_ws.receive_json()["type"] == "pong"

            # Zero SQLAlchemy pool connections checked out while both WS are open!
            checked_out = getattr(engine.pool, "checkedout", lambda: 0)()
            assert checked_out == 0

            # Closing session notifies and marks hub closed immediately
            closed = client.delete(
                f"/api/v1/device-remote-sessions/{sid}", headers=admin
            )
            assert closed.status_code == 200
            ev = browser_ws.receive_json()
            assert ev["name"] == "session.closed"


def test_p0_09_signaling_json_concurrent_writes_preserve_all_messages(client: TestClient):
    admin = _login(client)
    dev = _register_devices(client, runner_id="runner-conc", udids=["AND-CONC-1"])[0]
    device_id = str(dev["id"])
    client.post(
        f"/api/v1/devices/{device_id}/reservations",
        headers=admin,
        json={"duration_minutes": 30},
    )
    sid = client.post(
        f"/api/v1/devices/{device_id}/remote-sessions",
        headers=admin,
        json={"duration_minutes": 30},
    ).json()["id"]

    from autopilot_platform.core.schemas import SignalingMessageIn
    from autopilot_platform.platform.auth import AuthContext
    from autopilot_platform.platform.services.remote import sessions as remote_svc

    factory = session_factory()
    assert factory is not None
    runner_auth = AuthContext(kind="runner", role="runner", runner_id="runner-conc")

    def _post_ice(idx: int) -> None:
        with factory() as db:
            remote_svc.post_signaling(
                db,
                sid,
                runner_auth,
                SignalingMessageIn(
                    type="ice",
                    from_role="runner",
                    candidate={"idx": idx},
                ),
            )

    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(_post_ice, range(20)))

    polled = client.get(
        f"/api/v1/device-remote-sessions/{sid}/signaling-poll", headers=admin
    )
    assert polled.status_code == 200
    indices = {m.get("candidate", {}).get("idx") for m in polled.json()["messages"]}
    assert indices == set(range(20))


def test_p1_10_dual_controller_split_brain_prevented_after_promote_and_rejoin(
    client: TestClient,
):
    admin = _login(client)
    assert (
        client.post(
            "/api/v1/auth/users",
            headers=admin,
            json={"username": "host-split", "password": "Owner1234!", "duty": "user"},
        ).status_code
        == 200
    )
    owner = _login(client, "host-split", "Owner1234!")
    dev = _register_devices(client, runner_id="runner-split", udids=["AND-SPLIT-1"])[0]
    device_id = str(dev["id"])
    client.post(
        f"/api/v1/devices/{device_id}/reservations",
        headers=owner,
        json={"duration_minutes": 30},
    )
    sess = client.post(
        f"/api/v1/devices/{device_id}/remote-sessions",
        headers=owner,
        json={"duration_minutes": 30},
    ).json()
    sid = sess["id"]
    owner_pid = sess["participant_id"]

    joined_admin = client.post(
        f"/api/v1/devices/{device_id}/remote-sessions/join",
        headers=admin,
        json={"role": "viewer", "connection_id": "adm-split"},
    ).json()
    admin_pid = joined_admin["participant_id"]

    # Promote admin to controller
    assert (
        client.post(
            f"/api/v1/device-remote-sessions/{sid}/participants/{admin_pid}/promote",
            headers=owner,
        ).status_code
        == 200
    )

    # Owner leaves participant row -> must NOT fall back to controller!
    assert (
        client.delete(
            f"/api/v1/device-remote-sessions/{sid}/participants/{owner_pid}",
            headers=owner,
        ).status_code
        == 200
    )
    owner_view = client.get(
        f"/api/v1/device-remote-sessions/{sid}", headers=owner
    ).json()
    assert owner_view["participant_role"] == "viewer"
    assert (
        client.post(
            f"/api/v1/device-remote-sessions/{sid}/commands",
            headers=owner,
            json={"name": "clipboard.set", "payload": {"text": "blocked"}},
        ).status_code
        == 403
    )

    # Owner re-joins session while admin is active controller -> still viewer, no dual controller!
    rejoined = client.post(
        f"/api/v1/device-remote-sessions/{sid}/participants",
        headers=owner,
        json={"role": "controller", "connection_id": "owner-rejoin"},
    ).json()
    assert rejoined["participant_role"] == "viewer"
    participants = client.get(
        f"/api/v1/device-remote-sessions/{sid}/participants", headers=admin
    ).json()
    controllers = [p for p in participants if p["role"] == "controller"]
    assert len(controllers) == 1
    assert controllers[0]["id"] == admin_pid


def test_p1_11_reservation_and_remote_session_work_beyond_50_devices(client: TestClient):
    admin = _login(client)
    udids = [f"BULK-DEV-{i:03d}" for i in range(56)]
    devices = _register_devices(client, runner_id="runner-bulk-56", udids=udids)
    assert len(devices) == 56
    by_udid = {d["udid"]: d for d in devices}
    tail_device_id = str(by_udid["BULK-DEV-055"]["id"])

    res = client.post(
        f"/api/v1/devices/{tail_device_id}/reservations",
        headers=admin,
        json={"duration_minutes": 30, "reason": "beyond-50"},
    )
    assert res.status_code in (200, 201), res.text

    listed_res = client.get("/api/v1/device-reservations", headers=admin)
    assert listed_res.status_code == 200
    items = listed_res.json().get("items") or listed_res.json()
    assert any(r["device_id"] == tail_device_id for r in items)

    sess = client.post(
        f"/api/v1/devices/{tail_device_id}/remote-sessions",
        headers=admin,
        json={"duration_minutes": 30},
    )
    assert sess.status_code in (200, 201), sess.text


def _build_minimal_hevc_sps(
    width: int,
    height: int,
    *,
    crop_right: int = 0,
    crop_bottom: int = 0,
) -> bytes:
    bits: list[int] = []

    def put_bits(val: int, n: int) -> None:
        for shift in range(n - 1, -1, -1):
            bits.append((val >> shift) & 1)

    def put_ue(val: int) -> None:
        code = val + 1
        bit_len = code.bit_length()
        put_bits(0, bit_len - 1)
        put_bits(code, bit_len)

    # sps_video_parameter_set_id(4)=0, sps_max_sub_layers_minus1(3)=0, nesting(1)=1
    put_bits(0, 4)
    put_bits(0, 3)
    put_bits(1, 1)
    # 12 bytes profile_tier_level
    put_bits(0x016000000090000000000078, 96)
    put_ue(0)  # sps_id
    put_ue(1)  # chroma_format_idc = 1 (4:2:0, sub_w=2, sub_h=2)
    put_ue(width + 2 * crop_right)
    put_ue(height + 2 * crop_bottom)
    if crop_right or crop_bottom:
        put_bits(1, 1)
        put_ue(0)
        put_ue(crop_right)
        put_ue(0)
        put_ue(crop_bottom)
    else:
        put_bits(0, 1)
    put_bits(1, 1)  # stop bit
    while len(bits) % 8 != 0:
        put_bits(0, 1)
    rbsp = bytes(
        sum(bits[i + j] << (7 - j) for j in range(8))
        for i in range(0, len(bits), 8)
    )
    # NAL header for SPS (nal_unit_type = 33 -> (33 << 1) = 0x42, 0x01)
    return b"\x42\x01" + rbsp


def test_p1_10_ios_hevc_sps_dimensions_watchdog_and_retina_touch_scaling(monkeypatch):
    from autopilot_platform.runner.remote.ios.hevc_stream import (
        IosHevcStream,
        parse_hevc_sps_dimensions,
    )
    from autopilot_platform.runner.remote.ios.input_dispatch import (
        TouchState,
        dispatch_input,
    )

    sps_cropped = _build_minimal_hevc_sps(1180, 2556, crop_right=2, crop_bottom=2)
    assert parse_hevc_sps_dimensions(sps_cropped) == (1180, 2556)

    # Watchdog marks stream unhealthy when RTP goes silent
    stream = IosHevcStream("UDID-HEVC-WD")
    stream._silence_timeout = 0.25

    class SilentTransport:
        @staticmethod
        async def recv():
            await asyncio.sleep(0.08)
            raise asyncio.TimeoutError

    async def _exercise_watchdog():
        stream._healthy = True
        stream._last_rtp_at = time.monotonic() - 0.30
        await stream._recv_loop(SilentTransport(), None, 0, 0)

    # 宿主机未安装 pymobiledevice3 时注入最小 stub 以验证静默看门狗逻辑
    import sys as _sys
    import types as _types

    stub_mod = _types.ModuleType("pymobiledevice3.remote.core_device.screen_stream")
    stub_mod.depacketize_hevc = lambda *_a, **_k: []  # type: ignore[attr-defined]
    stub_mod.hevc_codec_string_from_sps = lambda *_a, **_k: "hvc1.1.6.L93.B0"  # type: ignore[attr-defined]
    stub_mod.hevc_decoder_configuration_record = lambda *_a, **_k: b"\x01"  # type: ignore[attr-defined]
    for pkg_name in (
        "pymobiledevice3",
        "pymobiledevice3.remote",
        "pymobiledevice3.remote.core_device",
    ):
        if pkg_name not in _sys.modules:
            monkeypatch.setitem(_sys.modules, pkg_name, _types.ModuleType(pkg_name))
    monkeypatch.setitem(
        _sys.modules, "pymobiledevice3.remote.core_device.screen_stream", stub_mod
    )

    asyncio.run(_exercise_watchdog())
    assert stream._healthy is False
    assert stream.health() is False

    # Retina touch scaling with HEVC display_w/display_h -> WDA logical points
    taps: list[tuple[int, int]] = []
    wda = SimpleNamespace(tap=lambda x, y: taps.append((x, y)))
    touch = TouchState()
    dispatch_input(
        wda,
        {"t": "touch", "action": 0, "x": 590, "y": 1278, "display_w": 1180, "display_h": 2556},
        touch_state=touch,
        display_w=393,
        display_h=852,
        device_w=393,
        device_h=852,
    )
    dispatch_input(
        wda,
        {"t": "touch", "action": 1, "x": 590, "y": 1278, "display_w": 1180, "display_h": 2556},
        touch_state=touch,
        display_w=393,
        display_h=852,
        device_w=393,
        device_h=852,
    )
    assert len(taps) == 1
    assert 195 <= taps[0][0] <= 198
    assert 425 <= taps[0][1] <= 427


def test_p1_10_webrtc_peer_manager_teardown_on_loop_thread_does_not_deadlock():
    from autopilot_platform.runner.remote.android.webrtc.async_runner import AsyncRunner
    from autopilot_platform.runner.remote.android.webrtc.peer_manager import PeerManager

    runner = AsyncRunner(name="test-webrtc-deadlock")
    runner.start()
    try:
        pm = PeerManager()
        pm._runner = runner
        closed_event = threading.Event()

        class FakePeerSession:
            sid = "s-loop"
            device_id = "d-loop"

            @staticmethod
            def detach_video_source():
                return None

            @staticmethod
            async def close():
                await asyncio.sleep(0.01)
                closed_event.set()

        pm._sessions[("s-loop", "d-loop")] = cast(Any, FakePeerSession())

        t0 = time.monotonic()

        async def _trigger_from_loop_thread():
            pm.close("s-loop", "d-loop")

        runner.run_sync(_trigger_from_loop_thread(), timeout=1.5)
        elapsed = time.monotonic() - t0
        assert elapsed < 1.0, f"teardown deadlocked on loop thread ({elapsed:.2f}s)"
        assert closed_event.wait(timeout=1.5)
    finally:
        runner.stop()
