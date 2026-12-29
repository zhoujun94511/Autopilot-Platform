"""Wave 2 platform backend regression & hardening tests (P1-1..P1-5, P2-1..P2-6, P2-11)."""

from __future__ import annotations

import inspect
import io
import zipfile
from datetime import timedelta

import pytest
from sqlalchemy.exc import IntegrityError, SQLAlchemyError

from autopilot_platform.core.constants import JobStatus
from autopilot_platform.core.schemas import (
    DeviceInfo,
    DeviceRemoteSessionCreate,
    HeartbeatIn,
    JobCreate,
    RunnerRegister,
    UserUpdate,
)
from autopilot_platform.platform.auth import AuthContext
from autopilot_platform.platform.core.db import init_db, reset_engine, session_factory
from autopilot_platform.platform.core.models import (
    DeviceRemoteSessionRow,
    DeviceReservationRow,
    DeviceRow,
    JobRow,
    OrganizationRow,
    ProjectRow,
    ScheduleRow,
    UserRow,
    new_id,
    utcnow,
)


@pytest.fixture()
def db_session(tmp_path, monkeypatch):
    monkeypatch.setenv("MC_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("MC_ARTIFACTS_DIR", str(tmp_path / "artifacts"))
    monkeypatch.setenv("MC_RUNTIME_CONFIG", str(tmp_path / "runtime.json"))
    monkeypatch.setenv("MC_ALLOW_RAW_PROJECT_DIR", "1")
    reset_engine()
    init_db(f"sqlite:///{(tmp_path / 'wave2.sqlite').as_posix()}")
    factory = session_factory()
    assert factory is not None
    db = factory()
    try:
        org = OrganizationRow(id="org-w2", name="Wave2 Org")
        proj = ProjectRow(id="proj-w2", name="Wave2 Proj", org_id="org-w2")
        admin = UserRow(
            id="u-admin-1",
            username="admin1",
            password_hash="x",
            role="admin",
            disabled=False,
        )
        db.add_all([org, proj, admin])
        db.commit()
        yield db
    finally:
        db.close()
        reset_engine()


def _admin_auth() -> AuthContext:
    return AuthContext(
        kind="user",
        username="admin1",
        user_id="u-admin-1",
        role="admin",
    )


def test_p1_1_store_job_report_stages_before_lock(db_session, monkeypatch):
    """P1-1: store_job_report must stage/extract evidence ZIP BEFORE lock_job_upload_claim."""
    from autopilot_platform.platform.services.reports import storage

    now = utcnow()
    job = JobRow(
        id=new_id(),
        name="stage-before-lock",
        status=JobStatus.RUNNING.value,
        project_id="proj-w2",
        platform="web",
        runner_id="r-stage",
        claimed_at=now,
        created_by="admin1",
    )
    db_session.add(job)
    db_session.commit()

    events: list[str] = []
    orig_stage = storage._stage_evidence
    orig_lock = storage.lock_job_upload_claim

    def spy_stage(dest_dir, archive):
        events.append("stage")
        return orig_stage(dest_dir, archive)

    def spy_lock(db, job_id, runner_id, claimed_at):
        events.append("lock")
        return orig_lock(db, job_id, runner_id, claimed_at)

    monkeypatch.setattr(storage, "_stage_evidence", spy_stage)
    monkeypatch.setattr(storage, "lock_job_upload_claim", spy_lock)

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("evidence/shot.png", b"\x89PNGFAKE")

    idx = storage.store_job_report(
        db_session,
        job.id,
        data=buf.getvalue(),
        filename="evidence.zip",
        runner_id="r-stage",
        claimed_at=now,
    )
    assert idx.job_id == job.id
    assert events == ["stage", "lock"]


def test_p1_2_idle_claim_zero_write_lock_and_async_route(db_session, monkeypatch):
    """P1-2: idle claim_job does not call lock_runner_for_execution; api_claim_job is async without Depends(get_session)."""
    from autopilot_platform.platform.api import jobs as jobs_api
    from autopilot_platform.platform.services.execution.jobs import lifecycle
    from autopilot_platform.platform.services.execution.runners.registry import register_runner

    assert inspect.iscoroutinefunction(jobs_api.api_claim_job)
    sig = inspect.signature(jobs_api.api_claim_job)
    assert "db" not in sig.parameters

    register_runner(db_session, RunnerRegister(runner_id="r-idle", capabilities=["web"]))

    called = {"lock": 0}
    orig_lock = lifecycle.lock_runner_for_execution

    def spy_lock(db, runner_id):
        called["lock"] += 1
        return orig_lock(db, runner_id)

    monkeypatch.setattr(lifecycle, "lock_runner_for_execution", spy_lock)

    # Empty queue: zero write lock on runners
    assert lifecycle.claim_job(db_session, "r-idle") is None
    assert called["lock"] == 0

    # Once a pending job exists, lock_runner_for_execution is called and job is claimed
    created = lifecycle.create_job(
        db_session,
        JobCreate(
            name="work",
            project_dir="/tmp/work",
            project_id="proj-w2",
            platform="web",
            preferred_runner_id="r-idle",
        ),
        auth=_admin_auth(),
    )
    claimed = lifecycle.claim_job(db_session, "r-idle")
    assert claimed is not None and claimed.id == created.id
    assert called["lock"] >= 1


def test_p1_3_create_remote_session_handles_integrity_error(db_session, monkeypatch):
    """P1-3: create_remote_session locks DeviceRow and turns IntegrityError into clean PermissionError."""
    from autopilot_platform.platform.services.execution.runners.registry import register_runner
    from autopilot_platform.platform.services.remote import sessions

    register_runner(db_session, RunnerRegister(runner_id="r-rem", capabilities=["android"]))
    dev = DeviceRow(
        id=new_id(),
        runner_id="r-rem",
        udid="ANDROID-REM-1",
        platform="android",
        state="ready",
    )
    db_session.add(dev)
    db_session.flush()
    res = DeviceReservationRow(
        id=new_id(),
        device_id=dev.id,
        user_id="u-admin-1",
        username="admin1",
        status="active",
        start_at=utcnow(),
        expires_at=utcnow() + timedelta(minutes=30),
    )
    dev.reservation_id = res.id
    db_session.add(res)
    db_session.commit()

    lock_calls = {"count": 0}
    orig_lock = sessions._lock_device_for_remote_session

    def spy_lock(db, device_id):
        lock_calls["count"] += 1
        return orig_lock(db, device_id)

    monkeypatch.setattr(sessions, "_lock_device_for_remote_session", spy_lock)

    orig_commit = db_session.commit

    def fail_commit():
        raise IntegrityError("INSERT", {}, Exception("uq_device_remote_session_active"))

    monkeypatch.setattr(db_session, "commit", fail_commit)
    try:
        with pytest.raises(PermissionError, match="已有进行中的远控会话"):
            sessions.create_remote_session(
                db_session,
                dev.id,
                DeviceRemoteSessionCreate(duration_minutes=30),
                _admin_auth(),
            )
    finally:
        monkeypatch.setattr(db_session, "commit", orig_commit)

    assert lock_calls["count"] == 1


def test_p1_4_force_release_notifies_ws_hub(db_session, monkeypatch):
    """P1-4: release_device_reservations_and_remote_sessions notifies WS hub to close active sessions."""
    from autopilot_platform.platform.services.execution.devices.scheduling import (
        release_device_reservations_and_remote_sessions,
    )
    from autopilot_platform.platform.services.execution.runners.registry import register_runner
    from autopilot_platform.platform.services.remote.hub import get_remote_socket_hub

    register_runner(db_session, RunnerRegister(runner_id="r-hub", capabilities=["android"]))
    dev = DeviceRow(
        id=new_id(),
        runner_id="r-hub",
        udid="ANDROID-HUB-1",
        platform="android",
        state="ready",
    )
    db_session.add(dev)
    db_session.flush()
    sess = DeviceRemoteSessionRow(
        id=new_id(),
        device_id=dev.id,
        runner_id="r-hub",
        udid=dev.udid,
        platform="android",
        user_id="u-admin-1",
        username="admin1",
        status="connected",
        created_at=utcnow(),
        expires_at=utcnow() + timedelta(minutes=30),
    )
    db_session.add(sess)
    db_session.commit()

    notified: list[tuple[str, dict | None]] = []
    hub = get_remote_socket_hub()
    orig_notify = hub.notify_and_close_session

    def spy_notify(session_id, event=None, *, code=1000):
        notified.append((session_id, event))
        return orig_notify(session_id, event, code=code)

    monkeypatch.setattr(hub, "notify_and_close_session", spy_notify)

    _res_n, remote_n = release_device_reservations_and_remote_sessions(
        db_session, [dev.id], reason="device_released"
    )
    assert remote_n == 1
    assert len(notified) == 1
    assert notified[0][0] == sess.id
    assert notified[0][1]["name"] == "session.closed"
    assert hub.is_session_closed(sess.id) is True


def test_p1_5_heartbeat_scopes_reservation_expiry_to_own_runner(db_session):
    """P1-5: heartbeat only expires reservations belonging to the heartbeating runner."""
    from autopilot_platform.platform.services.execution.runners.registry import (
        heartbeat,
        register_runner,
    )

    register_runner(db_session, RunnerRegister(runner_id="r-a", capabilities=["android"]))
    register_runner(db_session, RunnerRegister(runner_id="r-b", capabilities=["android"]))
    dev_a = DeviceRow(id=new_id(), runner_id="r-a", udid="UDID-A", platform="android", state="ready")
    dev_b = DeviceRow(id=new_id(), runner_id="r-b", udid="UDID-B", platform="android", state="ready")
    db_session.add_all([dev_a, dev_b])
    db_session.flush()
    past = utcnow() - timedelta(minutes=5)
    res_a = DeviceReservationRow(
        id=new_id(),
        device_id=dev_a.id,
        user_id="u-admin-1",
        username="admin1",
        status="active",
        start_at=past - timedelta(minutes=10),
        expires_at=past,
    )
    res_b = DeviceReservationRow(
        id=new_id(),
        device_id=dev_b.id,
        user_id="u-admin-1",
        username="admin1",
        status="active",
        start_at=past - timedelta(minutes=10),
        expires_at=past,
    )
    dev_a.reservation_id = res_a.id
    dev_b.reservation_id = res_b.id
    db_session.add_all([res_a, res_b])
    db_session.commit()

    heartbeat(
        db_session,
        HeartbeatIn(
            runner_id="r-a",
            devices=[DeviceInfo(udid="UDID-A", platform="android", state="ready")],
            inventory=[],
        ),
    )

    db_session.refresh(res_a)
    db_session.refresh(res_b)
    assert res_a.status == "expired"
    assert res_b.status == "active"


def test_p2_2_schedule_last_job_id_indexed():
    """P2-2: ScheduleRow.last_job_id has an index."""
    col = ScheduleRow.__table__.c.last_job_id
    assert col.index is True


def test_p2_3_retry_job_atomic_single_commit(db_session, monkeypatch):
    """P2-3: retry_job persists child job and parent_job_id in a single commit."""
    from autopilot_platform.platform.services.execution.jobs import lifecycle

    parent = JobRow(
        id=new_id(),
        name="failed-parent",
        status=JobStatus.FAILED.value,
        project_dir="/tmp/retry",
        project_id="proj-w2",
        platform="web",
        created_by="admin1",
    )
    db_session.add(parent)
    db_session.commit()

    commits = {"count": 0}
    orig_commit = db_session.commit

    def spy_commit():
        commits["count"] += 1
        return orig_commit()

    monkeypatch.setattr(db_session, "commit", spy_commit)

    child = lifecycle.retry_job(db_session, parent.id, auth=_admin_auth())
    assert commits["count"] == 1
    assert child.parent_job_id == parent.id


def test_p2_5_scheduler_loop_rolls_back_on_sqlalchemy_error(monkeypatch):
    """P2-5: scheduler_loop._run_tick rolls back DB session when a tick step raises SQLAlchemyError."""
    from autopilot_platform.platform.ops import scheduler_loop

    rollbacks = {"count": 0}

    class FakeDB:
        def rollback(self):
            rollbacks["count"] += 1

    monkeypatch.setattr(
        "autopilot_platform.platform.ops.scheduler_lock.try_acquire_scheduler_lease",
        lambda _db: True,
    )
    monkeypatch.setattr(
        "autopilot_platform.platform.services.execution.schedules.tick.tick_due_schedules",
        lambda _db: (_ for _ in ()).throw(SQLAlchemyError("simulated PG error")),
    )

    scheduler_loop._run_tick(FakeDB())
    assert rollbacks["count"] == 1


def test_p2_6_update_user_last_active_admin_guard(db_session):
    """P2-6: update_user blocks demoting or disabling the last active platform admin."""
    from sqlalchemy import delete

    from autopilot_platform.platform.artifacts import users_artifacts as ua

    # Ensure u-admin-1 is the ONLY active platform admin (init_db may seed a default admin).
    db_session.execute(delete(UserRow).where(UserRow.id != "u-admin-1"))
    db_session.commit()

    auth = _admin_auth()
    with pytest.raises(ValueError, match="最后一个活跃的平台管理员"):
        ua.update_user(db_session, "u-admin-1", UserUpdate(role="operator"), auth)
    with pytest.raises(ValueError, match="最后一个活跃的平台管理员"):
        ua.update_user(db_session, "u-admin-1", UserUpdate(disabled=True), auth)

    # Adding a second active admin allows demoting the first
    second = UserRow(
        id="u-admin-2",
        username="admin2",
        password_hash="x",
        role="admin",
        disabled=False,
    )
    db_session.add(second)
    db_session.commit()

    updated = ua.update_user(db_session, "u-admin-1", UserUpdate(role="operator"), auth)
    assert updated.role == "operator"


def test_p2_11_device_log_bus_append_does_not_resurrect_closed_session():
    """P2-11: append() must ignore lines for a closed session and not resurrect it."""
    from autopilot_platform.platform.services.remote import device_log_bus

    sid = f"closed-sess-{new_id()}"
    assert device_log_bus.append(sid, ["before-close"]) == 1
    device_log_bus.drop(sid)
    assert device_log_bus.is_closed(sid) is True
    assert device_log_bus.append(sid, ["after-close"]) == 0
    assert device_log_bus.is_closed(sid) is True
    assert device_log_bus._peek_state(sid) is None
