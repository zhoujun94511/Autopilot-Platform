"""双仓全链路代码审计（Chain 1~4）核心 P0/P1 修复回归测试（Platform 侧）。"""

from __future__ import annotations

import asyncio
from datetime import timedelta
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest

from autopilot_platform.platform.core.models import (
    DeviceRemoteSessionRow,
    DeviceReservationRow,
    DeviceRow,
    OrganizationRow,
    RunnerRow,
    UserRow,
    utcnow,
)
from autopilot_platform.platform.core.query_privacy import redact_query_string
from autopilot_platform.platform.core.settings import (
    oidc_frontend_redirect,
    production_security_errors,
    saml_frontend_redirect,
)
from autopilot_platform.platform.ops.runtime_config import validate_ops_config_values
from autopilot_platform.platform.services.execution.devices import scheduling
from autopilot_platform.platform.services.remote import reservations
from autopilot_platform.runner.remote.ios import file_ops as ios_file_ops
from autopilot_platform.runner.remote.ios.core_device_controller import (
    CoreDeviceController,
)
from autopilot_platform.runner.remote.ios.input_dispatch import TouchState, dispatch_input


def test_p0_2_coredevice_hevc_unrotated_portrait_landscape_no_double_rotation() -> None:
    """iOS 27 CoreDevice HEVC 帧始终为未旋转竖屏，横屏状态下不得二次旋转或信箱挤压。"""
    sent: list[tuple[int, int, int]] = []

    class _FakeSession:
        udid = "00008130-LANDSCAPE"
        alive = True
        rsd = object()
        media_stream_active = True
        hid_lock = asyncio.Lock()

        def run(self, coro: Any, timeout: float = 15.0) -> Any:
            _ = timeout
            return asyncio.run(coro)

        async def get_universal_hid(self) -> Any:
            class _Uni:
                @staticmethod
                async def send_touchscreen(state: int, hx: int, hy: int) -> None:
                    sent.append((state, hx, hy))

            return _Uni()

        async def reset_hid(self) -> None:
            return None

    ctrl = CoreDeviceController(_FakeSession())  # type: ignore[arg-type]
    ctrl.set_portrait_size(1000, 2000)
    ctrl.set_orientation("LANDSCAPE_LEFT")
    # 默认 raw_portrait_coords=True（未旋转 HEVC 画布）：左上角 (100, 200) 直接映射 (10%, 10%)
    hx, hy = ctrl._to_hid(100, 200)
    assert abs(hx - round(0.1 * 65535)) <= 1
    assert abs(hy - round(0.1 * 65535)) <= 1

    # 切为已旋转画布（如截屏/MJPEG）才按方向旋转
    ctrl.set_frame_rotated(True)
    rhx, rhy = ctrl._to_hid(2000, 0)
    assert (rhx, rhy) == (0, 0)


def test_p1_8_multi_runner_offline_hold_and_managed_runner_protection() -> None:
    """主 Runner 短暂离线但持活跃预约时，备 Runner 不可被提拔抢占；组织管理员不可管理 managed-local。"""
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from autopilot_platform.platform.auth import AuthContext
    from autopilot_platform.platform.core.models import Base

    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    db = sessionmaker(bind=engine)()
    now = utcnow()
    db.add_all(
        [
            OrganizationRow(id="org-1", name="Org 1"),
            UserRow(id="u1", username="u1", password_hash="x", role="operator"),
            RunnerRow(
                runner_id="run-a",
                hostname="h1",
                org_id="org-1",
                last_heartbeat_at=now - timedelta(hours=1),  # 离线
            ),
            RunnerRow(
                runner_id="run-b",
                hostname="h2",
                org_id="org-1",
                last_heartbeat_at=now,  # 在线
            ),
            RunnerRow(
                runner_id="managed-local",
                hostname="host",
                org_id="org-1",
                registration_source="managed",
                last_heartbeat_at=now,
            ),
            DeviceRow(
                id="dev-a",
                runner_id="run-a",
                udid="UDID-SPLIT",
                platform="ios",
                state="ready",
                reservation_id="res-a",
                updated_at=now,
            ),
            DeviceRow(
                id="dev-b",
                runner_id="run-b",
                udid="UDID-SPLIT",
                platform="ios",
                state="conflict",
                updated_at=now,
            ),
            DeviceReservationRow(
                id="res-a",
                device_id="dev-a",
                user_id="u1",
                username="u1",
                status="active",
                expires_at=now + timedelta(minutes=30),
            ),
            DeviceRemoteSessionRow(
                id="rem-a",
                device_id="dev-a",
                runner_id="run-a",
                udid="UDID-SPLIT",
                platform="ios",
                user_id="u1",
                username="u1",
                status="connected",
                created_at=now,
                expires_at=now + timedelta(minutes=30),
            ),
        ]
    )
    db.commit()

    scheduling.reconcile_multi_runner_udids(db, runner_id="run-b", seen_udids={"UDID-SPLIT"})
    db.commit()
    dev_b = db.get(DeviceRow, "dev-b")
    assert dev_b is not None and dev_b.state == scheduling.DEVICE_STATE_CONFLICT

    org_admin = AuthContext(
        kind="user", user_id="u1", username="u1", role="operator", org_id="org-1"
    )
    managed = db.get(RunnerRow, "managed-local")
    assert managed is not None
    assert reservations.can_user_manage_runner(db, org_admin, managed) is False


def test_p1_14_ios_file_ops_same_path_rename_is_safe_noop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    called: list[Any] = []
    monkeypatch.setattr(ios_file_ops, "_run", lambda *a, **k: called.append((a, k)))
    res = ios_file_ops.rename("udid-1", "/DCIM/a.jpg", "DCIM/a.jpg", app="")
    assert res["ok"] is True
    assert called == []


def test_p1_23_p2_13_p3_1_sso_redirect_ops_validation_and_query_privacy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("MC_OIDC_FRONTEND_REDIRECT", raising=False)
    monkeypatch.delenv("MC_SAML_FRONTEND_REDIRECT", raising=False)
    monkeypatch.setenv("MC_PLATFORM_URL", "https://mc.example.com")
    assert oidc_frontend_redirect() == "https://mc.example.com/"
    assert saml_frontend_redirect() == "https://mc.example.com/"

    monkeypatch.setenv("MC_OIDC_ENABLED", "1")
    monkeypatch.setenv("MC_OIDC_FRONTEND_REDIRECT", "http://127.0.0.1:5173/")
    monkeypatch.setenv("MC_JWT_SECRET", "s" * 40)
    monkeypatch.setenv("MC_DATABASE_URL", "postgresql://u:p@db.internal:5432/mc")
    errs = production_security_errors()
    assert any("MC_OIDC_FRONTEND_REDIRECT" in e for e in errs)

    neg_errs = validate_ops_config_values({"MC_ARTIFACT_MAX_MB": "-5"})
    assert neg_errs and any("MC_ARTIFACT_MAX_MB" in e for e in neg_errs)
    assert validate_ops_config_values({"MC_ARTIFACT_MAX_MB": "500"}) == []

    redacted = redact_query_string(b"code=secret_auth_code&invite=inv_tok&ok=1")
    assert b"secret_auth_code" not in redacted
    assert b"inv_tok" not in redacted
    assert b"ok=1" in redacted


def test_wda_touch_dispatch_cancel_resets_state() -> None:
    wda = MagicMock()
    ts = TouchState()
    dispatch_input(
        wda,
        {"t": "touch", "x": 10, "y": 20, "action": 0},
        touch_state=ts,
        display_w=100,
        display_h=200,
        device_w=100,
        device_h=200,
    )
    dispatch_input(
        wda,
        {"t": "touch", "x": 10, "y": 20, "action": 3},
        touch_state=ts,
        display_w=100,
        display_h=200,
        device_w=100,
        device_h=200,
    )
    wda.tap.assert_not_called()
    assert ts._down is None


def test_p1_21_design_document_project_id_traversal_blocked(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from autopilot_platform.platform.services.design.documents import crud as doc_crud

    monkeypatch.setattr(doc_crud, "uploads_root", lambda: tmp_path)
    with pytest.raises(ValueError):
        doc_crud._safe_project_dir("../escape")
