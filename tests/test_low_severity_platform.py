"""Targeted regression tests for Round-2 low-severity platform fixes."""

from __future__ import annotations

import threading
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session, sessionmaker

from autopilot_platform.core.constants import JobStatus
from autopilot_platform.core.schemas import DeviceRemoteParticipantJoinIn, ScheduleCreate
from autopilot_platform.platform.app import create_app
from autopilot_platform.platform.auth import AuthContext
from autopilot_platform.platform.core.db import Base, reset_engine
from autopilot_platform.platform.core.models import (
    DeviceRemoteParticipantRow,
    DeviceRemoteSessionRow,
    DeviceRow,
    JobRow,
    OrganizationMemberRow,
    OrganizationRow,
    ProjectMemberRow,
    ProjectRow,
    RunnerRow,
    ScheduleRow,
    UserRow,
    utcnow,
)
from autopilot_platform.platform.core.security import hash_password
from autopilot_platform.platform.core.settings import production_security_errors
from autopilot_platform.platform.ops import notify as notify_mod
from autopilot_platform.platform.ops import webhook_outbox
from autopilot_platform.platform.services.execution.jobs.lifecycle import reclaim_stale_jobs
from autopilot_platform.platform.services.execution.schedules.crud import (
    create_schedule,
    tick_due_schedules,
)
from autopilot_platform.platform.services.identity.api_tokens import (
    as_utc,
    create_api_token,
    verify_pat_token,
)
from autopilot_platform.platform.services.remote import sessions as remote_sessions
from autopilot_platform.platform.services.remote.hub import get_remote_socket_hub
from autopilot_platform.platform.services.remote.session_participants import (
    join_remote_session,
)


@pytest.fixture
def db(tmp_path):
    engine = create_engine(
        f"sqlite:///{tmp_path / 'low_sev.db'}",
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        yield session
    engine.dispose()


def test_pat_last_used_at_debounced(db: Session, monkeypatch):
    user = UserRow(id="u-pat-1", username="pat_user", role="operator")
    db.add(user)
    db.commit()

    row, raw_token = create_api_token(db, user_id=user.id, name="ci-token", scopes=["jobs:read"])
    assert row.last_used_at is None

    monkeypatch.setenv("MC_PAT_LAST_USED_DEBOUNCE_SEC", "60")
    t0 = utcnow()
    verified0 = verify_pat_token(db, raw_token, now=t0)
    assert verified0 is not None
    assert as_utc(verified0[0].last_used_at) == as_utc(t0)

    # Within debounce window: no write / no commit
    commits = 0
    orig_commit = db.commit

    def _counting_commit():
        nonlocal commits
        commits += 1
        return orig_commit()

    monkeypatch.setattr(db, "commit", _counting_commit)

    t1 = t0 + timedelta(seconds=25)
    verified1 = verify_pat_token(db, raw_token, now=t1)
    assert verified1 is not None
    assert commits == 0
    assert as_utc(verified1[0].last_used_at) == as_utc(t0)

    # Past debounce window: updates and commits
    t2 = t0 + timedelta(seconds=61)
    verified2 = verify_pat_token(db, raw_token, now=t2)
    assert verified2 is not None
    assert commits == 1
    assert as_utc(verified2[0].last_used_at) == as_utc(t2)

    # Debounce=0 updates immediately on every call
    monkeypatch.setenv("MC_PAT_LAST_USED_DEBOUNCE_SEC", "0")
    t3 = t2 + timedelta(seconds=1)
    verified3 = verify_pat_token(db, raw_token, now=t3)
    assert verified3 is not None
    assert commits == 2
    assert as_utc(verified3[0].last_used_at) == as_utc(t3)


def test_expire_remote_sessions_sql_filter_hub_invalidation_and_count(db: Session):
    now = utcnow()
    db.add(RunnerRow(runner_id="r-exp", last_heartbeat_at=now))
    db.add_all(
        [
            DeviceRow(id="dev-1", udid="u-1", runner_id="r-exp", platform="android"),
            DeviceRow(id="dev-2", udid="u-2", runner_id="r-exp", platform="android"),
            DeviceRow(id="dev-3", udid="u-3", runner_id="r-exp", platform="android"),
        ]
    )
    expired = DeviceRemoteSessionRow(
        id="sess-expired",
        device_id="dev-1",
        runner_id="r-exp",
        udid="u-1",
        platform="android",
        user_id="u1",
        username="u1",
        status="connected",
        created_at=now - timedelta(hours=2),
        expires_at=now - timedelta(seconds=5),
    )
    active = DeviceRemoteSessionRow(
        id="sess-active",
        device_id="dev-2",
        runner_id="r-exp",
        udid="u-2",
        platform="android",
        user_id="u1",
        username="u1",
        status="connected",
        created_at=now,
        expires_at=now + timedelta(minutes=30),
    )
    already_closed = DeviceRemoteSessionRow(
        id="sess-closed",
        device_id="dev-3",
        runner_id="r-exp",
        udid="u-3",
        platform="android",
        user_id="u1",
        username="u1",
        status="closed",
        created_at=now - timedelta(hours=3),
        expires_at=now - timedelta(hours=1),
    )
    db.add_all([expired, active, already_closed])
    db.commit()

    assert remote_sessions._count_active_remote_for_runner(db, "r-exp") == 2

    hub = get_remote_socket_hub()
    hub.invalidate_session("sess-expired", closed=False)
    hub.invalidate_session("sess-active", closed=False)

    closed_count = remote_sessions.expire_remote_sessions(db)
    assert closed_count == 1

    db.expire_all()
    assert db.get(DeviceRemoteSessionRow, "sess-expired").status == "closed"
    assert db.get(DeviceRemoteSessionRow, "sess-active").status == "connected"
    assert hub.is_session_closed("sess-expired") is True
    assert hub.is_session_closed("sess-active") is False
    assert remote_sessions._count_active_remote_for_runner(db, "r-exp") == 1


def test_production_cors_wildcard_rejected_with_credentials(monkeypatch):
    monkeypatch.setenv("MC_ENV", "production")
    monkeypatch.setenv("MC_API_TOKEN", "custom-runner-token-xyz")
    monkeypatch.setenv("MC_JWT_SECRET", "custom-jwt-secret-long-enough-123456")
    monkeypatch.setenv("MC_ADMIN_PASSWORD", "custom-admin-pass-xyz")
    monkeypatch.setenv("MC_ADMIN_API_TOKEN", "custom-admin-api-token-xyz")

    monkeypatch.setenv("MC_CORS_ORIGINS", "*")
    errs = production_security_errors()
    assert any("MC_CORS_ORIGINS" in e and "*" in e for e in errs)

    monkeypatch.setenv("MC_CORS_ORIGINS", "https://app.example.com, *")
    errs_list = production_security_errors()
    assert any("MC_CORS_ORIGINS" in e and "*" in e for e in errs_list)

    monkeypatch.setenv("MC_CORS_ORIGINS", "https://app.example.com")
    errs_ok = production_security_errors()
    assert not any("MC_CORS_ORIGINS" in e for e in errs_ok)

    # Non-production allows wildcard
    monkeypatch.setenv("MC_ENV", "development")
    monkeypatch.setenv("MC_CORS_ORIGINS", "*")
    assert not any("MC_CORS_ORIGINS" in e for e in production_security_errors())


def test_reclaim_stale_jobs_max_requeue_cap(db: Session, monkeypatch):
    monkeypatch.setenv("MC_JOB_MAX_RECLAIM_RETRIES", "2")
    monkeypatch.setenv("MC_ALERT_ON_STALE", "0")
    old = utcnow() - timedelta(hours=2)

    runner = RunnerRow(runner_id="r-cap", last_heartbeat_at=old)
    job = JobRow(
        id="job-requeue-cap",
        name="cap-test",
        status=JobStatus.RUNNING.value,
        platform="android",
        runner_id="r-cap",
        claimed_at=old,
        updated_at=old,
    )
    job.device_udids = ["missing-udid-1"]
    db.add_all([runner, job])
    db.commit()

    # Reclaim #1 -> requeued to PENDING
    assert reclaim_stale_jobs(db, older_than_sec=60) == ["job-requeue-cap"]
    refreshed = db.get(JobRow, "job-requeue-cap")
    assert refreshed is not None
    assert refreshed.status == JobStatus.PENDING.value
    assert "[requeue 1/2]" in (refreshed.error or "")

    # Simulate re-claim and going stale again -> Reclaim #2 -> requeued to PENDING
    refreshed.status = JobStatus.RUNNING.value
    refreshed.runner_id = "r-cap"
    refreshed.claimed_at = old
    refreshed.updated_at = old
    db.commit()

    assert reclaim_stale_jobs(db, older_than_sec=60) == ["job-requeue-cap"]
    refreshed = db.get(JobRow, "job-requeue-cap")
    assert refreshed is not None
    assert refreshed.status == JobStatus.PENDING.value
    assert "[requeue 2/2]" in (refreshed.error or "")

    # Simulate re-claim and going stale a 3rd time -> exceeds cap (2) -> FAILED
    refreshed.status = JobStatus.RUNNING.value
    refreshed.runner_id = "r-cap"
    refreshed.claimed_at = old
    refreshed.updated_at = old
    db.commit()

    assert reclaim_stale_jobs(db, older_than_sec=60) == ["job-requeue-cap"]
    refreshed = db.get(JobRow, "job-requeue-cap")
    assert refreshed is not None
    assert refreshed.status == JobStatus.FAILED.value
    assert "exceeded max requeue retries" in (refreshed.error or "")


def test_tick_due_schedules_disables_on_lost_permission(db: Session, caplog):
    org = OrganizationRow(id="org-sched-perm", name="SchedOrg")
    user = UserRow(id="u-sched-perm", username="sched_op", role="operator")
    proj = ProjectRow(id="p-sched-perm", org_id=org.id)
    org_member = OrganizationMemberRow(org_id=org.id, user_id=user.id, role="member")
    member = ProjectMemberRow(user_id=user.id, project_id=proj.id, role="member")
    db.add_all([org, user, proj, org_member, member])
    db.commit()

    auth = AuthContext(kind="user", user_id=user.id, username=user.username, role="operator")
    sched = create_schedule(
        db,
        ScheduleCreate(
            name="perm-check",
            project_id=proj.id,
            project_dir="/suite",
            platform="web",
            delay_sec=0,
            interval_sec=60,
            repeat=0,
        ),
        auth,
    )

    # Revoke creator's project write permission (downgrade to viewer)
    member.role = "viewer"
    db.commit()

    import logging

    target_logger = logging.getLogger(
        "autopilot_platform.platform.services.execution.schedules.crud"
    )
    prev_disabled = target_logger.disabled
    target_logger.disabled = False
    target_logger.addHandler(caplog.handler)
    try:
        with caplog.at_level("WARNING", logger=target_logger.name):
            fired = tick_due_schedules(db, now=utcnow() + timedelta(seconds=5))
    finally:
        target_logger.removeHandler(caplog.handler)
        target_logger.disabled = prev_disabled
    assert fired == []

    db.expire_all()
    row = db.get(ScheduleRow, sched.id)
    assert row is not None
    assert row.enabled is False
    assert row.next_run_at is None
    assert any("Disabling schedule" in rec.message for rec in caplog.records)


def test_join_remote_session_max_viewers_concurrent_safety(tmp_path):
    engine = create_engine(
        f"sqlite:///{tmp_path / 'concurrent_join.db'}",
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(engine)
    SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False)

    now = utcnow()
    with SessionLocal() as db:
        db.add(RunnerRow(runner_id="r-join", last_heartbeat_at=now))
        db.add(DeviceRow(id="dev-join", udid="u-join", runner_id="r-join", platform="android"))
        db.add(UserRow(id="u-host", username="host", role="operator"))
        for idx in range(5):
            db.add(UserRow(id=f"u-admin-{idx}", username=f"admin{idx}", role="admin"))
        db.add(
            DeviceRemoteSessionRow(
                id="sess-join",
                device_id="dev-join",
                runner_id="r-join",
                udid="u-join",
                platform="android",
                user_id="u-host",
                username="host",
                status="connected",
                max_viewers=1,
                created_at=now,
                expires_at=now + timedelta(minutes=30),
            )
        )
        db.commit()

    barrier = threading.Barrier(5)
    successes: list[str] = []
    errors: list[str] = []
    lock = threading.Lock()

    def _worker(idx: int):
        auth = AuthContext(
            kind="user",
            user_id=f"u-admin-{idx}",
            username=f"admin{idx}",
            role="admin",
        )
        barrier.wait()
        with SessionLocal() as sess:
            try:
                join_remote_session(
                    sess,
                    "sess-join",
                    DeviceRemoteParticipantJoinIn(connection_id=f"conn-{idx}"),
                    auth,
                )
                with lock:
                    successes.append(auth.user_id)
            except PermissionError as exc:
                with lock:
                    errors.append(str(exc))

    threads = [threading.Thread(target=_worker, args=(i,)) for i in range(5)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert len(successes) == 1
    assert len(errors) == 4
    with SessionLocal() as db:
        viewers = list(
            db.scalars(
                select(DeviceRemoteParticipantRow).where(
                    DeviceRemoteParticipantRow.session_id == "sess-join",
                    DeviceRemoteParticipantRow.role == "viewer",
                )
            ).all()
        )
        assert len(viewers) == 1
    engine.dispose()


def test_notify_job_event_rolls_back_caller_session_on_error(db: Session, monkeypatch):
    rolled_back = False
    orig_rollback = db.rollback

    def _spy_rollback():
        nonlocal rolled_back
        rolled_back = True
        return orig_rollback()

    def _boom(*args, **kwargs):
        raise RuntimeError("simulated db failure")

    monkeypatch.setattr(db, "rollback", _spy_rollback)
    monkeypatch.setattr(webhook_outbox, "enqueue_webhook_deliveries", _boom)

    notify_mod.notify_job_event(
        "job.failed",
        {"id": "j-1", "project_id": "p-1"},
        db=db,
    )
    assert rolled_back is True
    # Session remains usable after rollback
    assert db.scalars(select(ProjectRow)).all() == []


def test_webhook_subscription_rejects_org_id_when_project_has_no_org(tmp_path, monkeypatch):
    monkeypatch.setenv("MC_SCHEDULE_ENABLED", "0")
    monkeypatch.setenv("MC_ARTIFACTS_DIR", str(tmp_path / "artifacts"))
    monkeypatch.setenv("MC_APP_BUILDS_DIR", str(tmp_path / "app_builds"))
    monkeypatch.setenv("MC_JOB_LOGS_DIR", str(tmp_path / "job_logs"))
    monkeypatch.setenv("MC_RUNTIME_CONFIG", str(tmp_path / "mc_runtime_config.json"))
    db_path = tmp_path / "webhooks_org.db"
    reset_engine()
    app = create_app(database_url=f"sqlite:///{db_path.as_posix()}")

    from autopilot_platform.platform.core.db import session_factory

    with TestClient(app) as client:
        factory = session_factory()
        assert factory is not None
        with factory() as db:
            db.add(
                UserRow(
                    id="u-wh-admin",
                    username="wh_admin",
                    password_hash=hash_password("secret123"),
                    role="admin",
                )
            )
            db.add(ProjectRow(id="proj-no-org", org_id=""))
            db.add(ProjectRow(id="proj-org-a", org_id="org-a"))
            db.commit()

        token = client.post(
            "/api/v1/auth/login",
            json={"username": "wh_admin", "password": "secret123"},
        ).json()["access_token"]
        headers = {"Authorization": f"Bearer {token}"}

        # Project has no org, but caller supplies non-empty org_id -> 400
        r1 = client.post(
            "/api/v1/webhooks/subscriptions",
            headers=headers,
            json={
                "name": "bad-org-for-unorged-proj",
                "project_id": "proj-no-org",
                "org_id": "org-a",
                "url": "https://example.com/hook",
            },
        )
        assert r1.status_code == 400, r1.text

        # Project belongs to org-a, caller supplies org-b -> 400
        r2 = client.post(
            "/api/v1/webhooks/subscriptions",
            headers=headers,
            json={
                "name": "mismatched-org",
                "project_id": "proj-org-a",
                "org_id": "org-b",
                "url": "https://example.com/hook",
            },
        )
        assert r2.status_code == 400, r2.text

        # Project has no org and caller omits org_id -> 201
        r3 = client.post(
            "/api/v1/webhooks/subscriptions",
            headers=headers,
            json={
                "name": "valid-no-org",
                "project_id": "proj-no-org",
                "url": "https://example.com/hook",
            },
        )
        assert r3.status_code == 201, r3.text
    reset_engine()
