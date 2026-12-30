"""list_schedules must not leak across tenants for Runner/API-token principals."""

from __future__ import annotations

from dataclasses import replace

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from autopilot_platform.core.schemas import ScheduleCreate
from autopilot_platform.platform.auth import AuthContext
from autopilot_platform.platform.core.db import Base
from autopilot_platform.platform.core.models import ProjectRow, UserRow
from autopilot_platform.platform.services.execution.schedules.crud import (
    create_schedule,
    list_schedules,
)


@pytest.fixture
def db(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'sched_scope.db'}")
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        yield session
    engine.dispose()


@pytest.fixture
def admin(db):
    user = UserRow(id="adm-1", username="adm", role="admin")
    db.add_all([user, ProjectRow(id="pa", org_id="orgA"), ProjectRow(id="pb", org_id="orgB")])
    db.commit()
    auth = AuthContext(kind="user", user_id=user.id, username=user.username, role="admin")
    for pid in ("pa", "pb"):
        create_schedule(
            db, ScheduleCreate(project_id=pid, project_dir="/suite", platform="web", delay_sec=120), auth
        )
    return auth


def _ids(result):
    return sorted(s.project_id for s in result[0])


def test_runner_without_scope_gets_empty(db, admin):
    runner = AuthContext(kind="runner", role="runner", runner_id="r1")
    assert list_schedules(db, runner)[0] == []


def test_runner_scoped_to_project_a_does_not_see_b(db, admin):
    runner = AuthContext(kind="runner", role="runner", runner_id="r1", project_ids=("pa",))
    assert _ids(list_schedules(db, runner)) == ["pa"]
    with pytest.raises(PermissionError):
        list_schedules(db, runner, project_id="pb")


def test_runner_scoped_to_org(db, admin):
    runner = AuthContext(kind="runner", role="runner", runner_id="r1", org_id="orgB")
    assert _ids(list_schedules(db, runner)) == ["pb"]


def test_user_admin_behaviour_unchanged(db, admin):
    assert _ids(list_schedules(db, admin)) == ["pa", "pb"]
    assert _ids(list_schedules(db, replace(admin, org_id="orgA"))) == ["pa"]

