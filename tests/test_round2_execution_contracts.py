"""Round-two regressions at the SQLite service and persisted log boundaries."""
from __future__ import annotations

from dataclasses import replace
from datetime import timedelta

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from autopilot_platform.core.schemas import ScheduleCreate, ScheduleUpdate
from autopilot_platform.platform.artifacts import app_builds, users_artifacts
from autopilot_platform.platform.artifacts.cleanup import retry_storage_deletions
from autopilot_platform.platform.auth import AuthContext
from autopilot_platform.platform.core.db import Base
from autopilot_platform.platform.core.models import (
    AppBuildRow, ArtifactRow, JobRow, ProjectRow, ReportRow, ScheduleRow, StorageDeletionRow,
    UserRow, utcnow,
)
from autopilot_platform.platform.services.execution.jobs import list_jobs
from autopilot_platform.platform.services.execution.jobs.log_window import (
    append_job_log, job_log_path, read_job_log, read_job_log_event,
)
from autopilot_platform.platform.services.execution.schedules.crud import (
    create_schedule, run_schedule_now, tick_due_schedules, update_schedule,
)
from autopilot_platform.platform.services.reports import list_reports


@pytest.fixture
def db(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'round2.db'}")
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        yield session
    engine.dispose()


@pytest.fixture
def owner(db):
    user = UserRow(id="owner-01", username="planner", role="admin")
    db.add_all([user, ProjectRow(id="p1", org_id="org1")])
    db.commit()
    return AuthContext(kind="user", user_id=user.id, username=user.username, role=user.role)


def test_recreated_account_does_not_inherit_old_schedule(db, owner):
    schedule = create_schedule(db, ScheduleCreate(
        project_id="p1", project_dir="/suite", platform="web", delay_sec=120,
    ), owner)
    admin = AuthContext(kind="user", user_id="admin-2", username="other", role="admin")
    users_artifacts.delete_user(db, owner.user_id, admin)
    db.add(UserRow(id="owner-02", username=owner.username, role="admin"))
    db.commit()
    stored = db.get(ScheduleRow, schedule.id)
    assert stored and stored.creator_user_id == "owner-01"
    assert not stored.enabled and stored.next_run_at is None
    assert tick_due_schedules(db, now=utcnow() + timedelta(days=1)) == []
    with pytest.raises(PermissionError):
        run_schedule_now(db, schedule.id, replace(owner, user_id="owner-02"))


def test_schedule_patch_keeps_omitted_bindings_and_clears_explicit_nulls(db, owner):
    db.add_all([ArtifactRow(id="package", project_id="p1"), AppBuildRow(id="app", project_id="p1")])
    db.commit()
    created = create_schedule(db, ScheduleCreate(
        project_id="p1", artifact_id="package", app_build_id="app", preferred_runner_id="node",
    ), owner)
    unchanged = update_schedule(db, created.id, ScheduleUpdate(name="updated"), owner)
    assert (unchanged.artifact_id, unchanged.app_build_id, unchanged.preferred_runner_id) == ("package", "app", "node")
    update_schedule(db, created.id, ScheduleUpdate(
        project_dir="/suite", artifact_id=None, app_build_id=None, preferred_runner_id=None,
    ), owner)
    db.expire_all()
    fired = run_schedule_now(db, created.id, owner)
    job = db.get(JobRow, fired.last_job_id)
    assert job and job.project_dir == "/suite"
    assert (job.artifact_id, job.app_build_id, job.preferred_runner_id) == (None, None, None)


def test_org_scopes_resources_and_pagination_totals(db, owner):
    db.add(ProjectRow(id="p2", org_id="org2"))
    for pid in ("p1", "p2"):
        db.add_all([ArtifactRow(id=pid, project_id=pid), AppBuildRow(id=pid, project_id=pid),
                    JobRow(id=pid, project_id=pid, report=ReportRow(id=pid))])
    db.commit()
    for query in (list_jobs, list_reports, users_artifacts.list_artifacts, app_builds.list_app_builds):
        assert query(db, auth=owner)[1] == 2
        for org, expected in (("org1", "p1"), ("org2", "p2")):
            values, total = query(db, auth=replace(owner, org_id=org), page_size=1)
            assert total == 1
            assert (getattr(values[0], "id", None) or values[0].job_id) == expected


@pytest.mark.parametrize("kind", ["artifact", "app_build"])
def test_storage_deletion_is_recoverable_after_partial_io(db, tmp_path, monkeypatch, kind):
    import shutil

    model, remove, env = (
        (ArtifactRow, users_artifacts.delete_artifact, "MC_ARTIFACTS_DIR")
        if kind == "artifact" else
        (AppBuildRow, app_builds.delete_app_build, "MC_APP_BUILDS_DIR")
    )
    directory = tmp_path / kind
    monkeypatch.setenv(env, str(directory))
    resource = directory / "res"
    resource.mkdir(parents=True)
    packed = resource / "package"
    packed.write_bytes(b"package")
    db.add(model(id="res", stored_path=str(packed)))
    db.commit()
    with monkeypatch.context() as blocked:
        def interrupted(_root):
            packed.unlink()
            raise PermissionError("in use")
        blocked.setattr(shutil, "rmtree", interrupted)
        assert not remove(db, "res")
    with Session(db.get_bind()) as restarted:
        assert restarted.get(model, "res") is None
        assert restarted.get(StorageDeletionRow, (kind, "res")) is not None
        retry_storage_deletions(restarted)
        assert restarted.get(StorageDeletionRow, (kind, "res")) is None
    assert not resource.exists()


def test_log_cursor_survives_rollover_replace_and_legacy_log(tmp_path, monkeypatch):
    monkeypatch.setenv("MC_JOB_LOGS_DIR", str(tmp_path))
    job_log_path("job").write_bytes(b"12345678")
    append_job_log("job", "90", max_bytes=8)
    assert read_job_log_event("job", 8) == ("90", 8, 10, False)
    assert read_job_log_event("job", 1) == ("34567890", 2, 10, True)
    assert read_job_log("job", tail=3)[1]["offset"] == 10
    append_job_log("job", "done", replace=True, max_bytes=8)
    assert read_job_log_event("job", 10) == ("done", 11, 15, True)
    append_job_log("job", "", replace=True)
    assert read_job_log_event("job", 15) == ("", 16, 16, True)
