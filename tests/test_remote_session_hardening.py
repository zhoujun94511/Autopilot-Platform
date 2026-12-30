"""Remote session hardening: no resurrection, hub key isolation, membership revocation."""

from __future__ import annotations

import asyncio
from datetime import timedelta
from unittest.mock import MagicMock

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from autopilot_platform.platform.auth import AuthContext
from autopilot_platform.platform.core.models import (
    Base,
    DeviceRemoteSessionRow,
    DeviceReservationRow,
    DeviceRow,
    OrganizationMemberRow,
    OrganizationRow,
    ProjectMemberRow,
    ProjectRow,
    RunnerRow,
    UserRow,
    utcnow,
)
from autopilot_platform.platform.services.remote import sessions as sess_svc
from autopilot_platform.platform.services.remote.hub import DeviceRemoteSocketHub
from autopilot_platform.platform.services.remote.session_participants import (
    _assert_session_access,
)
from autopilot_platform.platform.tenancy import organizations as org_svc
from autopilot_platform.platform.tenancy import projects as proj_svc


def _make_db() -> Session:
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine)()


def _seed(db: Session) -> None:
    now = utcnow()
    db.add_all(
        [
            OrganizationRow(id="org-1", name="Org 1"),
            ProjectRow(id="proj-1", name="P1", org_id="org-1"),
            UserRow(id="u-admin", username="adm", password_hash="x", role="operator"),
            UserRow(id="u-1", username="u1", password_hash="x", role="operator"),
            OrganizationMemberRow(org_id="org-1", user_id="u-admin", role="owner"),
            OrganizationMemberRow(org_id="org-1", user_id="u-1", role="member"),
            ProjectMemberRow(project_id="proj-1", user_id="u-admin", role="owner"),
            ProjectMemberRow(project_id="proj-1", user_id="u-1", role="member"),
            RunnerRow(runner_id="run-1", hostname="h", org_id="org-1", last_heartbeat_at=now),
            DeviceRow(
                id="dev-1", runner_id="run-1", udid="U1", platform="android",
                state="ready", reservation_id="res-1", updated_at=now,
            ),
            DeviceReservationRow(
                id="res-1", device_id="dev-1", user_id="u-1", username="u1",
                status="active", expires_at=now + timedelta(hours=1),
            ),
            DeviceRemoteSessionRow(
                id="sess-1", device_id="dev-1", runner_id="run-1", udid="U1",
                platform="android", reservation_id="res-1", user_id="u-1",
                username="u1", status="connected", expires_at=now + timedelta(hours=1),
            ),
        ]
    )
    db.commit()


RUNNER_AUTH = AuthContext(kind="runner", runner_id="run-1")
USER_AUTH = AuthContext(kind="user", user_id="u-1", username="u1", role="operator")
ADMIN_AUTH = AuthContext(
    kind="user", user_id="u-admin", username="adm", role="operator", org_id="org-1"
)


def test_runner_status_does_not_reopen_closed_session() -> None:
    db = _make_db()
    _seed(db)
    row = db.get(DeviceRemoteSessionRow, "sess-1")
    row.status = "closed"
    row.closed_at = utcnow()
    db.commit()
    sess_svc.update_runner_status(db, "sess-1", RUNNER_AUTH, status="ready")
    sess_svc.update_runner_status(db, "sess-1", RUNNER_AUTH, status="connected")
    db.expire_all()
    assert db.get(DeviceRemoteSessionRow, "sess-1").status == "closed"


def test_runner_status_closed_invalidates_hub() -> None:
    db = _make_db()
    _seed(db)
    sess_svc.update_runner_status(db, "sess-1", RUNNER_AUTH, status="failed")
    from autopilot_platform.platform.services.remote.hub import get_remote_socket_hub

    assert get_remote_socket_hub().is_session_closed("sess-1")


def _ws() -> MagicMock:
    ws = MagicMock()

    async def _accept() -> None:
        return None

    ws.accept = _accept
    return ws


def test_connection_id_cannot_displace_runner_socket() -> None:
    async def run() -> None:
        hub = DeviceRemoteSocketHub()
        runner = await hub.connect("s", _ws(), role="runner", connection_id="runner-s")
        evil = await hub.connect(
            "s", _ws(), role="browser", participant_id="p-evil",
            connection_id="runner-s", user_id="u-evil",
        )
        assert hub.has_target("s", "runner")
        peers = hub._sessions["s"]
        assert runner in peers.values() and evil in peers.values()
        # Runner reconnect replaces only its own previous socket.
        runner2 = await hub.connect("s", _ws(), role="runner", connection_id="runner-s")
        peers = hub._sessions["s"]
        assert runner2 in peers.values() and runner not in peers.values()
        assert evil in peers.values()

    asyncio.run(run())


def test_org_member_removal_closes_remote_session_and_reservation() -> None:
    db = _make_db()
    _seed(db)
    org_svc.remove_org_member(db, "org-1", "u-1", ADMIN_AUTH)
    db.expire_all()
    assert db.get(DeviceRemoteSessionRow, "sess-1").status == "closed"
    assert db.get(DeviceReservationRow, "res-1").status == "released"
    assert db.get(DeviceRow, "dev-1").reservation_id is None


def test_project_member_removal_closes_remote_session_and_reservation() -> None:
    db = _make_db()
    _seed(db)
    proj_svc.remove_member(db, "proj-1", "u-1", ADMIN_AUTH)
    db.expire_all()
    assert db.get(DeviceRemoteSessionRow, "sess-1").status == "closed"
    assert db.get(DeviceReservationRow, "res-1").status == "released"
    assert db.get(DeviceRow, "dev-1").reservation_id is None


def test_owner_without_device_access_is_rejected() -> None:
    db = _make_db()
    _seed(db)
    row = db.get(DeviceRemoteSessionRow, "sess-1")
    _assert_session_access(db, USER_AUTH, row)  # still a member: allowed
    db.query(OrganizationMemberRow).filter_by(user_id="u-1").delete()
    db.commit()
    with pytest.raises(PermissionError):
        _assert_session_access(db, USER_AUTH, row)

