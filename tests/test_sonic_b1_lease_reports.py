"""Sonic Plan B1-L / B1-P 本轮补齐：reclaim 审计、孤儿 busy、报告 purge。"""

from __future__ import annotations

import os
import sys
from datetime import timedelta
from pathlib import Path

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

pytest.importorskip("fastapi")
pytest.importorskip("sqlalchemy")

from fastapi.testclient import TestClient
from sqlalchemy import select

from autopilot_platform.core.constants import DEFAULT_API_TOKEN, JobStatus
from autopilot_platform.platform.app import create_app
from autopilot_platform.platform.core.db import reset_engine, session_factory
from autopilot_platform.platform.core.models import DeviceRow, JobRow, ReportRow, new_id, utcnow
from list_page_helpers import page_items

TOKEN = {"X-API-Token": DEFAULT_API_TOKEN}


@pytest.fixture()
def client(tmp_path, monkeypatch):
    db_path = tmp_path / "mc_sonic_b1.db"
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


def _admin_headers(client: TestClient) -> dict:
    admin = client.post(
        "/api/v1/auth/login", json={"username": "admin", "password": "admin"}
    ).json()
    return {"Authorization": f"Bearer {admin['access_token']}"}


def test_scheduler_reclaim_writes_system_audit(client: TestClient, monkeypatch):
    """模拟 scheduler_loop：reclaim 后写 actor_kind=system 的 job.reclaim。"""
    rid = "r-sched-audit"
    client.post(
        "/api/v1/runners/register",
        headers=TOKEN,
        json={"runner_id": rid, "hostname": "h", "capabilities": ["android"]},
    )
    jid = client.post(
        "/api/v1/jobs",
        headers=TOKEN,
        json={ "project_id": "p-mc","name": "stale-aud", "project_dir": "/tmp/p", "platform": "android"},
    ).json()["id"]
    client.post(f"/api/v1/jobs/claim?runner_id={rid}", headers=TOKEN)

    factory = session_factory()
    assert factory is not None
    db = factory()
    try:
        from autopilot_platform.platform.core.models import RunnerRow

        job = db.get(JobRow, jid)
        assert job is not None
        job.updated_at = utcnow() - timedelta(seconds=7200)
        runner = db.get(RunnerRow, rid)
        assert runner is not None
        runner.last_heartbeat_at = utcnow() - timedelta(seconds=7200)
        db.commit()
    finally:
        db.close()

    from autopilot_platform.platform.services.execution.jobs.recovery import reclaim_stale_jobs
    from autopilot_platform.platform.ops import audit as audit_svc

    factory = session_factory()
    assert factory is not None
    db = factory()
    from autopilot_platform.platform.services.execution.jobs import lifecycle

    events = []

    def see_committed_job(event, out, _row):
        with factory() as observer:
            assert observer.get(JobRow, out.id).status == JobStatus.FAILED.value
        events.append((event, out.id))

    monkeypatch.setattr(lifecycle, "_fire_job_webhook", see_committed_job)
    try:
        stale = reclaim_stale_jobs(db)
        assert jid in stale
        assert events == [("job.failed", jid)]
        # 与 scheduler_loop 相同的审计落点
        audit_svc.write_audit(
            db,
            action="job.reclaim",
            actor="scheduler",
            actor_kind="system",
            resource_type="job",
            detail=f"count={len(stale)};job_ids={','.join(stale[:20])}",
        )
    finally:
        db.close()

    ah = _admin_headers(client)
    rows = page_items(client.get("/api/v1/audit?limit=100", headers=ah).json())
    hit = [
        x
        for x in rows
        if x.get("action") == "job.reclaim" and x.get("actor_kind") == "system"
    ]
    assert hit, rows
    assert hit[0].get("actor") == "scheduler"


@pytest.mark.parametrize("report_generation", [False, True])
def test_only_active_jobs_get_renewed_by_modern_runner(client: TestClient, report_generation: bool):
    runner_id = "r-job-lease"
    response = client.post("/api/v1/runners/register", headers=TOKEN, json={
        "runner_id": runner_id, "hostname": "host", "capabilities": ["android"],
    })
    assert response.is_success, response.text
    from autopilot_platform.platform.services.execution.jobs.recovery import reclaim_stale_jobs

    factory = session_factory()
    assert factory is not None
    before = utcnow() - timedelta(hours=2)
    with factory() as db:
        for job_id in ("active-job", "abandoned-job"):
            db.add(JobRow(
                id=job_id, name=job_id, status=JobStatus.RUNNING.value, platform="android",
                runner_id=runner_id, updated_at=before, claimed_at=before,
            ))
        db.add(DeviceRow(id="abandoned-device", udid="test-device", runner_id=runner_id,
                         platform="android", busy_job_id="abandoned-job", updated_at=before))
        db.commit()

    heartbeat: dict = {
        "runner_id": runner_id, "inventory": [{"udid": "test-device", "platform": "android"}],
        "devices": [{"udid": "test-device", "platform": "android"}], "active_job_ids": ["active-job"],
    }
    if report_generation:
        heartbeat["active_job_claims"] = {
            "active-job": before.isoformat(),
            "abandoned-job": (before - timedelta(minutes=1)).isoformat(),
        }
    response = client.post("/api/v1/runners/heartbeat", headers=TOKEN, json=heartbeat)
    assert response.is_success, response.text
    with factory() as db:
        assert reclaim_stale_jobs(db, older_than_sec=3600) == ["abandoned-job"]
        active = db.get(JobRow, "active-job")
        abandoned = db.get(JobRow, "abandoned-job")
        device = db.get(DeviceRow, "abandoned-device")
        assert active is not None and active.status == JobStatus.RUNNING.value
        assert abandoned is not None and abandoned.status == JobStatus.FAILED.value
        assert abandoned.claimed_at is None
        assert device is not None and device.busy_job_id is None


@pytest.mark.parametrize("acknowledge_stop", [False, True])
def test_cancelled_claim_retains_device_for_reported_cleanup(client, monkeypatch, acknowledge_stop):
    from autopilot_platform.platform.services.execution.devices import scheduling
    from autopilot_platform.platform.services.execution.runners import registry

    now = utcnow()
    claimed_at = now - timedelta(minutes=5)
    rid, jid, udid = "runner-cleanup", "job-cleanup", "device-cleanup"
    device = {"udid": udid, "platform": "android"}
    registered = client.post("/api/v1/runners/register", headers=TOKEN, json={"runner_id": rid})
    assert registered.is_success, registered.text
    factory = session_factory()
    assert factory is not None
    with factory() as db:
        db.add(JobRow(id=jid, status=JobStatus.CANCELLED.value, runner_id=rid,
                      updated_at=now - timedelta(seconds=100), claimed_at=claimed_at))
        db.add(DeviceRow(id=udid, udid=udid, runner_id=rid, platform="android", busy_job_id=jid))
        db.commit()

    monkeypatch.setattr(registry, "utcnow", lambda: now)
    report = {"runner_id": rid, "inventory": [device], "devices": [device],
              "active_job_ids": [jid], "active_job_claims": {jid: claimed_at.isoformat()}}
    response = client.post("/api/v1/runners/heartbeat", headers=TOKEN, json=report)
    assert response.is_success, response.text
    now += timedelta(seconds=30)
    monkeypatch.setattr(scheduling, "utcnow", lambda: now)
    with factory() as db:
        assert scheduling.reconcile_orphan_device_busy(db) == []
        assert db.get(DeviceRow, udid).busy_job_id == jid

    if acknowledge_stop:
        response = client.post(f"/api/v1/jobs/{jid}/complete",
                               params={"runner_id": rid, "claimed_at": claimed_at.isoformat()},
                               json={"status": "failed"}, headers=TOKEN)
        assert response.is_success, response.text
        with factory() as db:
            assert db.get(JobRow, jid).cancel_ack_at is not None
            assert db.get(DeviceRow, udid).busy_job_id is None
    else:
        now += timedelta(seconds=90)
        response = client.post("/api/v1/runners/heartbeat", headers=TOKEN, json=report)
        assert response.is_success, response.text
        with factory() as db:
            assert scheduling.reconcile_orphan_device_busy(db) == [udid]
            assert db.get(JobRow, jid).cancel_ack_at is None
            assert db.get(DeviceRow, udid).busy_job_id is None


@pytest.mark.parametrize("legacy_runner", [False, True])
def test_recovery_preserves_newer_claim_generation(client, monkeypatch, legacy_runner):
    from autopilot_platform.core.constants import JOB_LEASE_HEARTBEAT_CAPABILITY
    from autopilot_platform.platform.core.models import RunnerRow
    from autopilot_platform.platform.services.execution.jobs import lifecycle

    now = utcnow()
    original_claim = now - timedelta(hours=3)
    current_claim = now - timedelta(hours=2)
    stale_time = now - timedelta(hours=1)
    jid, rid = "job-generation", "runner-generation"
    factory = session_factory()
    assert factory is not None
    with factory() as db:
        runner = RunnerRow(runner_id=rid, last_heartbeat_at=now)
        runner.capabilities = [] if legacy_runner else [JOB_LEASE_HEARTBEAT_CAPABILITY]
        db.add(runner)
        db.add(JobRow(id=jid, status=JobStatus.RUNNING.value, runner_id=rid,
                      claimed_at=original_claim, updated_at=stale_time))
        db.commit()

    def observe_next_claim(*_args):
        with factory() as concurrent:
            concurrent.get(JobRow, jid).claimed_at = current_claim
            concurrent.commit()
        return legacy_runner

    seam = "is_online" if legacy_runner else "_job_lost_device"
    monkeypatch.setattr(lifecycle, seam, observe_next_claim)
    with factory() as db:
        assert lifecycle.reclaim_stale_jobs(db, older_than_sec=120) == []
    with factory() as db:
        job = db.get(JobRow, jid)
        assert job.status == JobStatus.RUNNING.value
        assert job.claimed_at == current_claim.replace(tzinfo=None)
        assert job.updated_at == stale_time.replace(tzinfo=None)


@pytest.mark.parametrize("terminal_status", [JobStatus.FAILED, JobStatus.CANCELLED])
def test_orphan_busy_cleared_on_reconcile(client: TestClient, terminal_status):
    rid = "r-orphan-busy"
    client.post(
        "/api/v1/runners/register",
        headers=TOKEN,
        json={"runner_id": rid, "hostname": "h"},
    )
    client.post(
        "/api/v1/runners/heartbeat",
        headers=TOKEN,
        json={
            "runner_id": rid,
            "inventory": [{"udid": "dev-orphan", "platform": "android"}], "devices": [{"udid": "dev-orphan", "platform": "android"}],
        },
    )
    jid = client.post(
        "/api/v1/jobs",
        headers=TOKEN,
        json={ "project_id": "p-mc",
            "name": "orphan",
            "project_dir": "/tmp/p",
            "device_udids": ["dev-orphan"],
            "preferred_runner_id": rid,
        },
    ).json()["id"]
    assert (
        client.post(f"/api/v1/jobs/claim?runner_id={rid}", headers=TOKEN).json()["id"]
        == jid
    )

    factory = session_factory()
    assert factory is not None
    db = factory()
    try:
        job = db.get(JobRow, jid)
        assert job is not None
        job.status = terminal_status.value
        job.updated_at = utcnow() - timedelta(seconds=180)
        db.commit()
        d = db.scalar(
            select(DeviceRow).where(
                DeviceRow.udid == "dev-orphan", DeviceRow.runner_id == rid
            )
        )
        assert d is not None
        assert d.busy_job_id == jid
    finally:
        db.close()

    from autopilot_platform.platform.services.execution.devices.operations import (
        reconcile_orphan_device_busy,
    )

    factory = session_factory()
    assert factory is not None
    db = factory()
    try:
        cleared = reconcile_orphan_device_busy(db)
        assert "dev-orphan" in cleared
        d = db.scalar(
            select(DeviceRow).where(
                DeviceRow.udid == "dev-orphan", DeviceRow.runner_id == rid
            )
        )
        assert d is not None
        assert d.busy_job_id is None
    finally:
        db.close()


def test_job_report_purge_terminal_only(client: TestClient, monkeypatch):
    monkeypatch.setenv("MC_JOB_REPORT_RETENTION_DAYS", "30")
    from autopilot_platform.platform.ops.runtime_config import reload_runtime_config

    reload_runtime_config()

    rid = "r-rep-purge"
    client.post(
        "/api/v1/runners/register",
        headers=TOKEN,
        json={"runner_id": rid, "hostname": "h", "capabilities": ["android"]},
    )
    client.post(
        "/api/v1/runners/heartbeat",
        headers=TOKEN,
        json={"runner_id": rid, "inventory": [], "devices": []},
    )
    jid = client.post(
        "/api/v1/jobs",
        headers=TOKEN,
        json={ "project_id": "p-mc","name": "rep-purge", "project_dir": "/tmp/p", "platform": "android"},
    ).json()["id"]
    client.post(f"/api/v1/jobs/claim?runner_id={rid}", headers=TOKEN)
    client.post(f"/api/v1/jobs/{jid}/running?runner_id={rid}", headers=TOKEN)
    client.post(
        f"/api/v1/jobs/{jid}/complete?runner_id={rid}",
        headers=TOKEN,
        json={
            "status": "succeeded",
            "report": {
                "report_path": "/runner/local/report.html",
                "passed": 1,
                "failed": 0,
                "total": 1,
                "duration_ms": 10,
                "summary": "ok",
            },
        },
    )
    html = b"<html>purge-me</html>"
    r = client.post(
        f"/api/v1/jobs/{jid}/report?runner_id={rid}",
        headers=TOKEN,
        files={"file": ("report.html", html, "text/html")},
    )
    assert r.status_code == 200
    assert client.get(f"/api/v1/jobs/{jid}/report", headers=TOKEN).status_code == 200

    factory = session_factory()
    assert factory is not None
    db = factory()
    try:
        rep = db.scalar(select(ReportRow).where(ReportRow.job_id == jid))
        assert rep is not None
        rep.created_at = utcnow() - timedelta(days=60)
        db.commit()
    finally:
        db.close()

    ah = _admin_headers(client)
    reports_dir = Path(os.environ["MC_REPORTS_DIR"]) / jid
    from autopilot_platform.platform.services.reports import storage

    with monkeypatch.context() as locked:
        def deny_removal(path):
            assert path == reports_dir
            # An unsuccessful recursive remove can already have deleted some contents.
            next(path.glob("*.html")).unlink()
            raise PermissionError("report file is open")

        locked.setattr(storage.shutil, "rmtree", deny_removal)
        denied = client.post("/api/v1/reports/purge?older_than_days=30", headers=ah)
        assert denied.status_code == 200
        assert denied.json()["deleted"] == 0
        assert client.get(f"/api/v1/jobs/{jid}/report", headers=TOKEN).status_code == 404
        assert all(row["job_id"] != jid for row in page_items(client.get("/api/v1/reports", headers=ah).json()))
        with factory() as db:
            pending = db.scalar(select(ReportRow).where(ReportRow.job_id == jid))
            assert pending is not None and pending.pending_delete_at is not None
        retry = client.post(
            f"/api/v1/jobs/{jid}/report?runner_id={rid}",
            headers=TOKEN, files={"file": ("report.html", html, "text/html")},
        )
        assert retry.status_code == 503

    r = client.post("/api/v1/reports/purge?older_than_days=30", headers=ah)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["deleted"] >= 1
    assert body["older_than_days"] == 30
    assert client.get(f"/api/v1/jobs/{jid}/report", headers=TOKEN).status_code == 404

    assert not reports_dir.is_dir()
    with factory() as db:
        assert db.scalar(select(ReportRow).where(ReportRow.job_id == jid)) is None

    rows = page_items(client.get("/api/v1/audit?limit=50", headers=ah).json())
    assert any(x.get("action") == "report.purge" for x in rows)


def test_scheduler_auto_purge_reports_when_retention_set(client: TestClient, monkeypatch):
    """scheduler tick 在 retention>0 时调用 purge_job_reports。"""
    monkeypatch.setenv("MC_JOB_REPORT_RETENTION_DAYS", "30")
    from autopilot_platform.platform.ops.runtime_config import reload_runtime_config

    reload_runtime_config()

    rid = "r-auto-purge"
    client.post(
        "/api/v1/runners/register",
        headers=TOKEN,
        json={"runner_id": rid, "hostname": "h", "capabilities": ["android"]},
    )
    jid = client.post(
        "/api/v1/jobs",
        headers=TOKEN,
        json={ "project_id": "p-mc","name": "auto-purge", "project_dir": "/tmp/p", "platform": "android"},
    ).json()["id"]
    client.post(f"/api/v1/jobs/claim?runner_id={rid}", headers=TOKEN)
    client.post(f"/api/v1/jobs/{jid}/running?runner_id={rid}", headers=TOKEN)
    client.post(
        f"/api/v1/jobs/{jid}/complete?runner_id={rid}",
        headers=TOKEN,
        json={
            "status": "succeeded",
            "report": {
                "report_path": "r.html",
                "passed": 1,
                "failed": 0,
                "total": 1,
                "duration_ms": 1,
                "summary": "ok",
            },
        },
    )
    client.post(
        f"/api/v1/jobs/{jid}/report?runner_id={rid}",
        headers=TOKEN,
        files={"file": ("report.html", b"<html>x</html>", "text/html")},
    )

    factory = session_factory()
    assert factory is not None
    db = factory()
    try:
        rep = db.scalar(select(ReportRow).where(ReportRow.job_id == jid))
        assert rep is not None
        rep.created_at = utcnow() - timedelta(days=60)
        db.commit()
    finally:
        db.close()

    from autopilot_platform.platform.services.reports.storage import purge_job_reports

    factory = session_factory()
    assert factory is not None
    db = factory()
    try:
        deleted, days = purge_job_reports(db)
        assert deleted >= 1
        assert days == 30
    finally:
        db.close()

    assert client.get(f"/api/v1/jobs/{jid}/report", headers=TOKEN).status_code == 404


def test_job_report_purge_skips_running(client: TestClient, monkeypatch):
    monkeypatch.setenv("MC_JOB_REPORT_RETENTION_DAYS", "1")
    from autopilot_platform.platform.ops.runtime_config import reload_runtime_config

    reload_runtime_config()

    rid = "r-rep-run"
    client.post(
        "/api/v1/runners/register",
        headers=TOKEN,
        json={"runner_id": rid, "hostname": "h", "capabilities": ["android"]},
    )
    jid = client.post(
        "/api/v1/jobs",
        headers=TOKEN,
        json={ "project_id": "p-mc","name": "running-rep", "project_dir": "/tmp/p", "platform": "android"},
    ).json()["id"]
    client.post(f"/api/v1/jobs/claim?runner_id={rid}", headers=TOKEN)
    client.post(f"/api/v1/jobs/{jid}/running?runner_id={rid}", headers=TOKEN)

    factory = session_factory()
    assert factory is not None
    db = factory()
    try:
        db.add(
            ReportRow(
                id=new_id(),
                job_id=jid,
                report_path="x",
                stored_path="",
                created_at=utcnow() - timedelta(days=10),
            )
        )
        db.commit()
    finally:
        db.close()

    ah = _admin_headers(client)
    r = client.post("/api/v1/reports/purge?older_than_days=1", headers=ah)
    assert r.status_code == 200
    assert r.json()["deleted"] == 0

    factory = session_factory()
    assert factory is not None
    db = factory()
    try:
        still = db.scalar(select(ReportRow).where(ReportRow.job_id == jid))
        assert still is not None
    finally:
        db.close()
