"""Round-2 Wave C 多租户同名 UDID 隔离、同域预约防抢占、Web 远控踢人断流、Android 装包签名冲突与 iOS 空文件拉取回归测试。"""

from __future__ import annotations

import asyncio
import base64
import subprocess
from datetime import timedelta
from pathlib import Path
from unittest.mock import MagicMock, patch

from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from autopilot_platform.platform.api.devices import _assert_manage_udid
from autopilot_platform.platform.auth import AuthContext
from autopilot_platform.platform.core.models import (
    Base,
    DeviceReservationRow,
    DeviceRow,
    JobRow,
    OrganizationMemberRow,
    OrganizationRow,
    RunnerRow,
    UserRow,
    utcnow,
)
from autopilot_platform.platform.services.execution.devices import scheduling
from autopilot_platform.platform.services.remote import device_log_bus
from autopilot_platform.platform.services.remote.hub import DeviceRemoteSocketHub
from autopilot_platform.runner.remote.android import app_manager
from autopilot_platform.runner.remote.ios import file_ops as ios_file_ops


def _make_db() -> Session:
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine)()


def test_cross_tenant_colliding_udid_release_maintenance_and_collapse_isolated() -> None:
    db = _make_db()
    now = utcnow()
    db.add_all(
        [
            OrganizationRow(id="org-a", name="Org A"),
            OrganizationRow(id="org-b", name="Org B"),
            UserRow(id="u-admin-a", username="admin_a", password_hash="x", role="operator"),
            UserRow(id="u-admin-b", username="admin_b", password_hash="x", role="operator"),
            OrganizationMemberRow(org_id="org-a", user_id="u-admin-a", role="admin"),
            OrganizationMemberRow(org_id="org-b", user_id="u-admin-b", role="admin"),
            RunnerRow(runner_id="run-a", hostname="ha", org_id="org-a", last_heartbeat_at=now),
            RunnerRow(runner_id="run-b", hostname="hb", org_id="org-b", last_heartbeat_at=now),
            JobRow(id="job-a", name="ja", status="pending"),
            JobRow(id="job-b", name="jb", status="running", runner_id="run-b"),
            DeviceRow(
                id="dev-a",
                runner_id="run-a",
                udid="emulator-5554",
                platform="android",
                state="busy",
                busy_job_id="job-a",
                updated_at=now,
            ),
            DeviceRow(
                id="dev-b",
                runner_id="run-b",
                udid="emulator-5554",
                platform="android",
                state="busy",
                busy_job_id="job-b",
                updated_at=now,
            ),
        ]
    )
    db.commit()

    auth_a = AuthContext(kind="user", user_id="u-admin-a", username="admin_a", role="operator", org_id="org-a")
    auth_plat = AuthContext(kind="user", user_id="u-root", username="root", role="admin", org_id="")

    # 1. 看板折叠按安全域隔离：平台管理员同时可见两组织的两个独立 device_id
    vis_ids = scheduling.visible_tr_device_ids(db, auth=auth_plat)
    assert {"dev-a", "dev-b"}.issubset(vis_ids)

    # 2. Org A 管理员不再因 Org B 存在同名 emulator-5554 而被 403 拒绝，且仅释放/维护 Org A 的设备行
    rows_a = _assert_manage_udid(db, auth_a, "emulator-5554")
    assert [r.id for r in rows_a] == ["dev-a"]

    rids_a = [r.runner_id for r in rows_a]
    scheduling.set_device_maintenance(db, "emulator-5554", True, release=True, runner_ids=rids_a, auth=auth_a)

    dev_a = db.get(DeviceRow, "dev-a")
    dev_b = db.get(DeviceRow, "dev-b")
    job_b = db.get(JobRow, "job-b")
    assert dev_a is not None and dev_a.admin_disabled is True and not dev_a.busy_job_id
    assert dev_b is not None and dev_b.admin_disabled is False and dev_b.busy_job_id == "job-b"
    assert job_b is not None and job_b.status == "running"


def test_same_domain_multi_runner_udid_arbitration_respects_active_reservation() -> None:
    db = _make_db()
    now = utcnow()
    db.add_all(
        [
            OrganizationRow(id="org-1", name="Org 1"),
            UserRow(id="u1", username="u1", password_hash="x", role="operator"),
            RunnerRow(runner_id="runner-a", hostname="h1", org_id="org-1", last_heartbeat_at=now),
            RunnerRow(runner_id="runner-b", hostname="h2", org_id="org-1", last_heartbeat_at=now),
            DeviceRow(
                id="d-a",
                runner_id="runner-a",
                udid="SERIAL-XYZ",
                platform="android",
                state="ready",
                updated_at=now,
            ),
            DeviceRow(
                id="d-b",
                runner_id="runner-b",
                udid="SERIAL-XYZ",
                platform="android",
                state="ready",
                reservation_id="res-1",
                updated_at=now,
            ),
            DeviceReservationRow(
                id="res-1",
                device_id="d-b",
                user_id="u1",
                username="u1",
                status="active",
                expires_at=now + timedelta(minutes=30),
            ),
        ]
    )
    db.commit()

    # runner-a 字典序小于 runner-b，但 d-b 有活跃预约：必须保留 d-b 为主，把 d-a 压为 conflict 且拒绝 runner-a 抢占
    scheduling.reconcile_multi_runner_udids(db, runner_id="runner-a", seen_udids={"SERIAL-XYZ"})
    db.commit()
    d_a = db.get(DeviceRow, "d-a")
    d_b = db.get(DeviceRow, "d-b")
    assert d_b is not None and d_b.state != scheduling.DEVICE_STATE_CONFLICT
    assert d_a is not None and d_a.state == scheduling.DEVICE_STATE_CONFLICT
    assert scheduling.udid_exclusive_for_runner(db, "runner-a", "SERIAL-XYZ") is False


def test_hub_closes_kicked_participant_sockets_and_log_bus_drop_stays_closed() -> None:
    async def _run() -> None:
        hub = DeviceRemoteSocketHub()
        ws_keep = MagicMock()
        closed_codes: list[int] = []

        async def _close_kicked(code: int = 1000, reason: str = "") -> None:
            closed_codes.append(code)

        ws_kicked = MagicMock()
        ws_kicked.close = _close_kicked

        await hub.connect("s-1", ws_keep, role="browser", participant_id="p-host", user_id="u-host", accept=False)
        await hub.connect("s-1", ws_kicked, role="browser", participant_id="p-view", user_id="u-view", accept=False)

        n = hub.close_participant_sockets("s-1", "p-view")
        await asyncio.sleep(0.05)
        assert n == 1
        assert closed_codes != []

    asyncio.run(_run())

    sid = "sess-drop-test"
    device_log_bus.append(sid, ["line1"])
    device_log_bus.drop(sid)
    _seq, lines = device_log_bus.wait_lines(sid, 0, timeout=0.05)
    assert lines == []
    assert device_log_bus.subscriber_count(sid) == 0


def test_android_install_detects_signature_mismatch_from_stderr_and_ios_pull_allows_empty_file(
    tmp_path: Path,
) -> None:
    apk = tmp_path / "demo.apk"
    apk.write_bytes(b"PK\x03\x04fake")

    fake_completed = subprocess.CompletedProcess(
        args=["adb", "install"],
        returncode=1,
        stdout="Performing Streamed Install\n",
        stderr="adb: failed to install demo.apk: Failure [INSTALL_FAILED_UPDATE_INCOMPATIBLE: Package com.example.demo signatures do not match]\n",
    )
    with patch.object(app_manager, "_adb_executable", return_value="adb"), patch.object(
        app_manager.subprocess, "run", return_value=fake_completed
    ):
        res = app_manager.install_local_apk("serial-1", str(apk), force_replace=False)
    assert res["ok"] is False
    assert res.get("error_code") == "signature_mismatch"
    assert res.get("existing_package") == "com.example.demo"

    def _fake_ios_run(_udid: str, args: list[str], **_kwargs):
        for tok in args:
            if tok.startswith("--dstPath="):
                dst = Path(tok.split("=", 1)[1])
                (dst / "empty.txt").write_bytes(b"")
        return subprocess.CompletedProcess(args=args, returncode=0, stdout="", stderr="")

    with patch.object(ios_file_ops, "_run", side_effect=_fake_ios_run):
        chunks = ios_file_ops.pull("udid-1", "/Documents/empty.txt", app="com.demo.app")
    assert b"".join(base64.b64decode(c) for c in chunks) == b""
