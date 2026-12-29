"""CaseRunRow 规范化入库、单用例趋势聚合与 /api/v1/reports/case-trends API 测试。"""

from __future__ import annotations

import os
import sys
from datetime import timedelta

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

pytest.importorskip("fastapi")
pytest.importorskip("sqlalchemy")

from fastapi.testclient import TestClient
from sqlalchemy import select

from autopilot_platform.platform.app import create_app
from autopilot_platform.platform.core.security import hash_password
from autopilot_platform.platform.core.db import reset_engine, session_factory
from autopilot_platform.platform.core.models import (
    CaseRunRow,
    JobRow,
    OrganizationMemberRow,
    OrganizationRow,
    ProjectMemberRow,
    ProjectRow,
    UserRow,
    new_id,
    utcnow,
)
from autopilot_platform.platform.services.reports.case_trends import (
    query_case_trends,
    sync_case_runs,
)
from autopilot_platform.platform.services.reports.storage import _sync_result_cases


@pytest.fixture()
def client(tmp_path, monkeypatch):
    db_path = tmp_path / "mc_case_trends.db"
    url = f"sqlite:///{db_path.as_posix()}"
    monkeypatch.setenv("MC_ARTIFACTS_DIR", str(tmp_path / "artifacts"))
    monkeypatch.setenv("MC_REPORTS_DIR", str(tmp_path / "reports"))
    monkeypatch.setenv("MC_ADMIN_USER", "admin")
    monkeypatch.setenv("MC_ADMIN_PASSWORD", "admin")
    monkeypatch.setenv("MC_SCHEDULE_ENABLED", "0")
    monkeypatch.setenv("MC_RUNTIME_CONFIG", str(tmp_path / "mc_runtime_config.json"))
    monkeypatch.setenv("MC_JOB_LOGS_DIR", str(tmp_path / "job_logs"))
    reset_engine()
    from autopilot_platform.platform.ops.runtime_config import reload_runtime_config

    reload_runtime_config()
    app = create_app(database_url=url)
    with TestClient(app) as c:
        yield c
    reset_engine()
    reload_runtime_config()


def _login_headers(client: TestClient, username: str, password: str) -> dict[str, str]:
    resp = client.post(
        "/api/v1/auth/login", json={"username": username, "password": password}
    )
    assert resp.status_code == 200, resp.text
    return {"Authorization": f"Bearer {resp.json()['access_token']}"}


def test_sync_case_runs_idempotency(client: TestClient):
    factory = session_factory()
    assert factory is not None
    db = factory()
    try:
        job1 = JobRow(id=new_id(), name="job-1", project_id="proj-a", status="succeeded")
        job2 = JobRow(id=new_id(), name="job-2", project_id="proj-a", status="failed")
        db.add_all([job1, job2])
        db.commit()

        payload1 = {
            "finished_at": utcnow().isoformat(),
            "cases": [
                {
                    "name": "login_case",
                    "logical_case_id": "LC-1",
                    "status": "passed",
                    "flaky": False,
                    "retry_count": 0,
                    "duration_ms": 1200,
                },
                {
                    "name": "pay_case",
                    "case_id": "LC-2",
                    "status": "failed",
                    "flaky": True,
                    "retry_count": 2,
                    "duration_ms": 3400,
                    "fail_class": "timeout",
                    "error_message": "timed out waiting for button",
                },
            ],
        }
        inserted = sync_case_runs(db, job1, payload1)
        db.commit()
        assert inserted == 2

        # Add a second job to verify replacing job1 does not touch job2
        sync_case_runs(
            db,
            job2,
            {
                "cases": [
                    {"name": "other_case", "status": "passed", "duration_ms": 500}
                ]
            },
        )
        db.commit()

        # Re-sync job1 with updated payload -> idempotent replacement
        payload1_v2 = {
            "finished_at": utcnow().isoformat(),
            "cases": [
                {
                    "name": "login_case",
                    "logical_case_id": "LC-1",
                    "status": "passed",
                    "flaky": True,
                    "retry_count": 1,
                    "duration_ms": 1500,
                },
            ],
        }
        inserted_v2 = sync_case_runs(db, job1, payload1_v2)
        db.commit()
        assert inserted_v2 == 1

        j1_rows = list(
            db.scalars(select(CaseRunRow).where(CaseRunRow.job_id == job1.id)).all()
        )
        assert len(j1_rows) == 1
        assert j1_rows[0].case_name == "login_case"
        assert j1_rows[0].case_id == "LC-1"
        assert j1_rows[0].status == "PASS"
        assert j1_rows[0].flaky is True
        assert j1_rows[0].retry_count == 1
        assert j1_rows[0].duration_ms == 1500

        j2_rows = list(
            db.scalars(select(CaseRunRow).where(CaseRunRow.job_id == job2.id)).all()
        )
        assert len(j2_rows) == 1
    finally:
        db.close()


def test_query_case_trends_metrics_and_window(client: TestClient):
    factory = session_factory()
    assert factory is not None
    db = factory()
    try:
        now = utcnow()
        durations = [100, 200, 300, 400, 500]
        statuses = ["PASS", "PASS", "FAIL", "PASS", "PASS"]
        flakies = [False, True, False, False, False]

        for idx, (dur, st, flk) in enumerate(zip(durations, statuses, flakies)):
            j = JobRow(id=new_id(), name=f"j-{idx}", project_id="proj-trend", status="succeeded")
            db.add(j)
            db.flush()
            db.add(
                CaseRunRow(
                    id=new_id(),
                    job_id=j.id,
                    project_id="proj-trend",
                    case_name="checkout",
                    case_id="TC-100",
                    status=st,
                    flaky=flk,
                    retry_count=1 if flk else 0,
                    duration_ms=dur,
                    created_at=now - timedelta(days=5 - idx),
                )
            )

        # Out-of-window run (30 days ago) should be excluded when days=14
        old_job = JobRow(id=new_id(), name="j-old", project_id="proj-trend", status="failed")
        db.add(old_job)
        db.flush()
        db.add(
            CaseRunRow(
                id=new_id(),
                job_id=old_job.id,
                project_id="proj-trend",
                case_name="checkout",
                case_id="TC-100",
                status="FAIL",
                flaky=False,
                duration_ms=9999,
                created_at=now - timedelta(days=30),
            )
        )

        # Different project should be excluded
        other_job = JobRow(id=new_id(), name="j-other", project_id="proj-other", status="succeeded")
        db.add(other_job)
        db.flush()
        db.add(
            CaseRunRow(
                id=new_id(),
                job_id=other_job.id,
                project_id="proj-other",
                case_name="checkout",
                case_id="TC-100",
                status="FAIL",
                duration_ms=50,
                created_at=now,
            )
        )
        db.commit()

        trends = query_case_trends(db, project_id="proj-trend", days=14, limit=50)
        assert len(trends) == 1
        item = trends[0]
        assert item["case_name"] == "checkout"
        assert item["case_id"] == "TC-100"
        assert item["total_runs"] == 5
        assert item["passed"] == 4
        assert item["failed"] == 1
        assert item["flaky_runs"] == 1
        assert item["pass_rate"] == 0.8
        assert item["flaky_rate"] == 0.2
        assert item["p50_duration_ms"] == 300
        assert item["p95_duration_ms"] == 480
        assert item["last_status"] == "PASS"
        assert item["last_run_at"]
    finally:
        db.close()


def test_case_trends_api_authz_and_response(client: TestClient):
    factory = session_factory()
    assert factory is not None
    db = factory()
    try:
        org = OrganizationRow(id="org-trends", name="Org Trends")
        proj = ProjectRow(id="proj-api", name="Proj API", org_id="org-trends")
        alice = UserRow(
            id=new_id(),
            username="alice",
            password_hash=hash_password("Password123!"),
            role="operator",
        )
        bob = UserRow(
            id=new_id(),
            username="bob",
            password_hash=hash_password("Password123!"),
            role="operator",
        )
        db.add_all([org, proj, alice, bob])
        db.flush()
        db.add_all(
            [
                OrganizationMemberRow(
                    id=new_id(), org_id="org-trends", user_id=alice.id, role="member"
                ),
                OrganizationMemberRow(
                    id=new_id(), org_id="org-trends", user_id=bob.id, role="member"
                ),
                ProjectMemberRow(
                    id=new_id(), project_id="proj-api", user_id=alice.id, role="viewer"
                ),
            ]
        )
        job = JobRow(id=new_id(), name="api-job", project_id="proj-api", status="succeeded")
        db.add(job)
        db.flush()
        _sync_result_cases(
            db,
            job,
            {
                "finished_at": utcnow().isoformat(),
                "cases": [
                    {
                        "name": "smoke_home",
                        "case_id": "SM-1",
                        "status": "passed",
                        "duration_ms": 250,
                    },
                    {
                        "name": "smoke_cart",
                        "case_id": "SM-2",
                        "status": "failed",
                        "flaky": True,
                        "retry_count": 1,
                        "duration_ms": 800,
                        "fail_class": "assertion",
                    },
                ],
            },
        )
        db.commit()
    finally:
        db.close()

    # 1) Unauthenticated -> 401
    unauth = client.get("/api/v1/reports/case-trends", params={"project_id": "proj-api"})
    assert unauth.status_code == 401

    # 2) Outsider -> 403
    bob_hdr = _login_headers(client, "bob", "Password123!")
    denied = client.get(
        "/api/v1/reports/case-trends",
        headers=bob_hdr,
        params={"project_id": "proj-api"},
    )
    assert denied.status_code == 403

    # 3) Project viewer -> 200 with aggregated trends
    alice_hdr = _login_headers(client, "alice", "Password123!")
    ok = client.get(
        "/api/v1/reports/case-trends",
        headers=alice_hdr,
        params={"project_id": "proj-api", "days": 14, "limit": 10},
    )
    assert ok.status_code == 200, ok.text
    body = ok.json()
    assert body["project_id"] == "proj-api"
    assert body["days"] == 14
    assert body["limit"] == 10
    assert body["total"] == 2
    assert len(body["items"]) == 2
    by_name = {it["case_name"]: it for it in body["items"]}
    assert by_name["smoke_home"]["pass_rate"] == 1.0
    assert by_name["smoke_cart"]["failed"] == 1
    assert by_name["smoke_cart"]["flaky_rate"] == 1.0
    assert by_name["smoke_cart"]["p50_duration_ms"] == 800
    assert by_name["smoke_cart"]["p95_duration_ms"] == 800
