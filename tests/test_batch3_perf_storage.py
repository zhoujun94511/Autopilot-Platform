"""Batch 3 Platform Backend performance & storage regression tests (PF-M3, PF-M4, PF-M5, PF-M7, PF-M8)."""

from __future__ import annotations

import io
import json
import shutil
import zipfile
from datetime import timedelta
from pathlib import Path

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from autopilot_platform.core.constants import JobStatus
from autopilot_platform.core.schemas import JobCreate
from autopilot_platform.platform.artifacts import storage as artifact_storage
from autopilot_platform.platform.artifacts.app_builds import (
    _app_build_has_active_references,
    list_app_builds,
)
from autopilot_platform.platform.artifacts.storage import (
    LocalArtifactStore,
    S3ArtifactStore,
    reset_artifact_store,
)
from autopilot_platform.platform.artifacts.users_artifacts import (
    _artifact_has_active_references,
    list_artifacts,
)
from autopilot_platform.platform.auth import AuthContext
from autopilot_platform.platform.authz.acl import in_clause_chunked
from autopilot_platform.platform.core.models import (
    AppBuildRow,
    ArtifactRow,
    Base,
    DeviceRow,
    JobRow,
    OrganizationMemberRow,
    OrganizationRow,
    ProjectMemberRow,
    ProjectRow,
    ReportRow,
    ResourceAclRow,
    RunnerRow,
    ScheduleRow,
    UserRow,
    WebhookDeliveryRow,
    new_id,
    utcnow,
)
from autopilot_platform.platform.ops import scheduler_loop, webhook_outbox
from autopilot_platform.platform.services.execution.jobs import lifecycle as jobs_lifecycle
from autopilot_platform.platform.services.execution.schedules.crud import list_schedules
from autopilot_platform.platform.services.reports import storage as report_storage


@pytest.fixture()
def db_session(tmp_path: Path):
    db_file = tmp_path / "batch3.db"
    engine = create_engine(
        f"sqlite:///{db_file.as_posix()}",
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(engine)
    SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    session = SessionLocal()
    try:
        yield session, SessionLocal
    finally:
        session.close()
        engine.dispose()


def _make_zip_bytes(files: dict[str, bytes | str]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, content in files.items():
            zf.writestr(name, content)
    return buf.getvalue()


def _seed_multi_tenant_data(db):
    org_a = OrganizationRow(id="org-a", name="Org A")
    org_b = OrganizationRow(id="org-b", name="Org B")
    proj_a1 = ProjectRow(id="proj-a1", name="A1", org_id="org-a")
    proj_a2 = ProjectRow(id="proj-a2", name="A2", org_id="org-a")
    proj_b1 = ProjectRow(id="proj-b1", name="B1", org_id="org-b")

    user_member = UserRow(id="u-mem", username="alice", password_hash="x", role="operator")
    user_org_admin = UserRow(id="u-oadmin", username="bob", password_hash="x", role="operator")
    user_sys_admin = UserRow(id="u-sadmin", username="root", password_hash="x", role="admin")

    db.add_all([org_a, org_b, proj_a1, proj_a2, proj_b1, user_member, user_org_admin, user_sys_admin])
    db.flush()

    db.add_all(
        [
            OrganizationMemberRow(id=new_id(), org_id="org-a", user_id="u-mem", role="member"),
            OrganizationMemberRow(id=new_id(), org_id="org-a", user_id="u-oadmin", role="admin"),
            ProjectMemberRow(id=new_id(), project_id="proj-a1", user_id="u-mem", role="member"),
        ]
    )

    now = utcnow()
    # Create resources across proj-a1, proj-a2, proj-b1, and legacy empty project_id
    for idx, pid in enumerate(["proj-a1", "proj-a2", "proj-b1", ""]):
        ts = now + timedelta(seconds=idx)
        jid = f"job-{idx}"
        aid = f"art-{idx}"
        bid = f"bld-{idx}"
        sid = f"sch-{idx}"
        db.add(
            ArtifactRow(
                id=aid,
                name=f"art-{idx}",
                filename="p.zip",
                stored_path=f"/tmp/{aid}.zip",
                extract_path=f"/tmp/{aid}",
                size_bytes=10,
                uploaded_by="root",
                project_id=pid,
                created_at=ts,
            )
        )
        db.add(
            AppBuildRow(
                id=bid,
                name=f"bld-{idx}",
                filename="app.apk",
                platform="android",
                stored_path=f"/tmp/{bid}.apk",
                size_bytes=10,
                uploaded_by="root",
                project_id=pid,
                created_at=ts,
            )
        )
        db.add(
            JobRow(
                id=jid,
                name=f"job-{idx}",
                status=JobStatus.SUCCEEDED.value,
                project_dir="/tmp/p",
                project_id=pid,
                platform="android",
                created_by="root",
                created_at=ts,
                updated_at=ts,
            )
        )
        db.add(
            ReportRow(
                id=f"rep-{idx}",
                job_id=jid,
                report_path="report.html",
                passed=1,
                failed=0,
                total=1,
                created_at=ts,
            )
        )
        db.add(
            ScheduleRow(
                id=sid,
                name=f"sch-{idx}",
                enabled=True,
                project_dir="/tmp/p",
                project_id=pid,
                platform="android",
                creator_user_id="u-sadmin",
                created_by="root",
                created_at=ts,
                updated_at=ts,
            )
        )

    # Grant explicit same-org ACL on proj-a2 items (idx=1) and cross-org ACL on proj-b1 (idx=2)
    for rtype, rid in [
        ("job", "job-1"),
        ("artifact", "art-1"),
        ("app_build", "bld-1"),
        ("schedule", "sch-1"),
        ("job", "job-2"),
        ("artifact", "art-2"),
        ("app_build", "bld-2"),
        ("schedule", "sch-2"),
    ]:
        db.add(
            ResourceAclRow(
                id=new_id(),
                resource_type=rtype,
                resource_id=rid,
                user_id="u-mem",
                permission="read",
            )
        )
    db.commit()


# ---------------------------------------------------------------------------
# PF-M3: SQL visibility pushdown + SQL pagination + chunked IN
# ---------------------------------------------------------------------------


def test_pf_m3_sql_visibility_pushdown_and_pagination(db_session):
    db, _ = db_session
    _seed_multi_tenant_data(db)

    auth_admin = AuthContext(kind="user", username="root", user_id="u-sadmin", role="admin")
    auth_oadmin = AuthContext(kind="user", username="bob", user_id="u-oadmin", role="operator")
    auth_member = AuthContext(kind="user", username="alice", user_id="u-mem", role="operator")
    auth_pat_admin = AuthContext(
        kind="user",
        username="root",
        user_id="u-sadmin",
        role="admin",
        token_id="tok-1",
        token_project_id="proj-a1",
    )

    # Unrestricted admin sees all 4 (including legacy empty project_id)
    jobs_all, total = jobs_lifecycle.list_jobs(db, page=1, page_size=2, auth=auth_admin)
    assert total == 4 and len(jobs_all) == 2
    arts_all, total = list_artifacts(db, page=1, page_size=10, auth=auth_admin)
    assert total == 4 and len(arts_all) == 4
    blds_all, total = list_app_builds(db, page=1, page_size=10, auth=auth_admin)
    assert total == 4 and len(blds_all) == 4
    schs_all, total = list_schedules(db, auth_admin, page=1, page_size=10)
    assert total == 4 and len(schs_all) == 4
    reps_all, total = report_storage.list_reports(db, page=1, page_size=2, auth=auth_admin)
    assert total == 4 and len(reps_all) == 2

    # Org admin sees proj-a1 & proj-a2 only (2 items)
    jobs_oa, total = jobs_lifecycle.list_jobs(db, page=1, page_size=10, auth=auth_oadmin)
    assert total == 2 and {j.project_id for j in jobs_oa} == {"proj-a1", "proj-a2"}
    reps_oa, total = report_storage.list_reports(db, page=1, page_size=1, auth=auth_oadmin)
    assert total == 2 and len(reps_oa) == 1

    # Member sees proj-a1 (member) + proj-a2 (same-org ACL), NOT proj-b1 (cross-org ACL) or legacy ""
    jobs_m, total = jobs_lifecycle.list_jobs(db, page=1, page_size=10, auth=auth_member)
    assert total == 2 and {j.id for j in jobs_m} == {"job-0", "job-1"}
    arts_m, total = list_artifacts(db, page=1, page_size=10, auth=auth_member)
    assert total == 2 and {a.id for a in arts_m} == {"art-0", "art-1"}
    blds_m, total = list_app_builds(db, page=1, page_size=10, auth=auth_member)
    assert total == 2 and {b.id for b in blds_m} == {"bld-0", "bld-1"}
    schs_m, total = list_schedules(db, auth_member, page=1, page_size=10)
    assert total == 2 and {s.id for s in schs_m} == {"sch-0", "sch-1"}
    reps_m, total = report_storage.list_reports(db, page=1, page_size=10, auth=auth_member)
    assert total == 2 and {r.job_id for r in reps_m} == {"job-0", "job-1"}

    # Project-scoped PAT restricts even platform admin to proj-a1 only
    jobs_pat, total = jobs_lifecycle.list_jobs(db, page=1, page_size=10, auth=auth_pat_admin)
    assert total == 1 and [j.id for j in jobs_pat] == ["job-0"]
    reps_pat, total = report_storage.list_reports(db, page=1, page_size=10, auth=auth_pat_admin)
    assert total == 1 and [r.job_id for r in reps_pat] == ["job-0"]


def test_pf_m3_in_clause_chunked_large_set():
    big_ids = [f"p-{i}" for i in range(1205)]
    clause = in_clause_chunked(ProjectRow.id, big_ids, chunk_size=500)
    compiled = str(clause.compile())
    # Should produce 3 OR-ed IN chunks (500 + 500 + 205)
    assert compiled.count(" IN ") == 3


# ---------------------------------------------------------------------------
# PF-M4: claim_job SQL pre-filter + bounded scan + empty-claim backoff
# ---------------------------------------------------------------------------


def test_pf_m4_claim_job_sql_prefilter_and_bounded_scan(db_session, monkeypatch):
    db, _ = db_session
    monkeypatch.setenv("MC_CLAIM_SCAN_LIMIT", "2")

    now = utcnow()
    db.add(OrganizationRow(id="org-1", name="Org 1"))
    db.add(ProjectRow(id="proj-1", name="P1", org_id="org-1"))
    db.add(ProjectRow(id="proj-2", name="P2", org_id="org-1"))
    runner = RunnerRow(
        runner_id="r-1",
        last_heartbeat_at=now,
        org_id="org-1",
    )
    runner.capabilities = ["web"]
    runner.project_ids = ["proj-1"]
    db.add(runner)

    # Create 5 jobs with preferred_runner_id="r-other" (must be SQL-prefiltered out,
    # NOT consuming our scan limit of 2!)
    for i in range(5):
        db.add(
            JobRow(
                id=f"other-{i}",
                name=f"other-{i}",
                status=JobStatus.PENDING.value,
                project_dir="/tmp/p",
                project_id="proj-1",
                platform="web",
                preferred_runner_id="r-other",
                created_at=now + timedelta(seconds=i),
                updated_at=now + timedelta(seconds=i),
            )
        )
    # Create 5 jobs in proj-2 (out of runner project scope -> SQL-prefiltered out)
    for i in range(5):
        db.add(
            JobRow(
                id=f"outscope-{i}",
                name=f"outscope-{i}",
                status=JobStatus.PENDING.value,
                project_dir="/tmp/p",
                project_id="proj-2",
                platform="web",
                created_at=now + timedelta(seconds=10 + i),
                updated_at=now + timedelta(seconds=10 + i),
            )
        )
    # Create 1 eligible job for r-1 in proj-1
    db.add(
        JobRow(
            id="eligible-1",
            name="eligible-1",
            status=JobStatus.PENDING.value,
            project_dir="/tmp/p",
            project_id="proj-1",
            platform="web",
            created_at=now + timedelta(seconds=30),
            updated_at=now + timedelta(seconds=30),
        )
    )
    db.commit()

    claimed = jobs_lifecycle.claim_job(db, "r-1")
    assert claimed is not None
    assert claimed.id == "eligible-1"


def test_pf_m4_claim_job_wait_stepped_backoff(monkeypatch):
    sleeps: list[float] = []
    fake_now = [100.0]

    def fake_monotonic() -> float:
        return fake_now[0]

    def fake_sleep(sec: float) -> None:
        sleeps.append(round(sec, 2))
        fake_now[0] += sec

    class _DummySession:
        def close(self) -> None:
            pass

    monkeypatch.setattr(jobs_lifecycle, "session_factory", lambda: _DummySession)
    monkeypatch.setattr(jobs_lifecycle, "claim_job", lambda _db, _rid: None)
    monkeypatch.setattr(jobs_lifecycle.time, "monotonic", fake_monotonic)
    monkeypatch.setattr(jobs_lifecycle.time, "sleep", fake_sleep)

    result = jobs_lifecycle.claim_job_wait("r-1", wait_sec=5)
    assert result is None
    # Expect stepped backoff: 0.5 -> 1.0 -> 2.0 -> remaining 1.5
    assert sleeps == [0.5, 1.0, 2.0, 1.5]


# ---------------------------------------------------------------------------
# PF-M5: Webhook outbox decoupled from DB tx + lease renewal + EXISTS queries
# ---------------------------------------------------------------------------


def test_pf_m5_webhook_delivery_decoupled_from_tx_and_recovers_stuck_sending(
    db_session, monkeypatch
):
    db, SessionLocal = db_session
    now = utcnow()
    row_pending = WebhookDeliveryRow(
        id="wh-1",
        event="job.failed",
        url="https://example.com/hook",
        payload_json='{"ok":true}',
        status="pending",
        attempt_count=0,
        max_attempts=3,
        next_retry_at=now - timedelta(seconds=5),
        created_at=now - timedelta(seconds=10),
    )
    row_stuck = WebhookDeliveryRow(
        id="wh-stuck",
        event="job.failed",
        url="https://example.com/hook-stuck",
        payload_json='{"stuck":true}',
        status="sending",
        attempt_count=1,
        max_attempts=3,
        next_retry_at=now - timedelta(seconds=5),
        created_at=now - timedelta(seconds=20),
    )
    db.add_all([row_pending, row_stuck])
    db.commit()

    observed_during_http: dict[str, tuple[str, object]] = {}

    def fake_deliver(url: str, body: bytes, *, event: str, secret: str = "", timeout_sec: float = 10.0):
        # Open an independent session to verify Phase 1 committed 'sending' + lease BEFORE HTTP I/O
        check_db = SessionLocal()
        try:
            rows = list(check_db.scalars(select(WebhookDeliveryRow)).all())
            for r in rows:
                observed_during_http[r.id] = (r.status, r.next_retry_at)
        finally:
            check_db.close()
        return True, 200, ""

    monkeypatch.setattr(webhook_outbox, "deliver_webhook_http", fake_deliver)
    stats = webhook_outbox.process_pending_webhooks(db, limit=10, now=now, lease_sec=60)
    assert stats == {"processed": 2, "delivered": 2, "retried": 0, "dead": 0}
    assert observed_during_http["wh-1"][0] == "sending"
    assert observed_during_http["wh-stuck"][0] == "sending"

    db.expire_all()
    assert db.get(WebhookDeliveryRow, "wh-1").status == "delivered"
    assert db.get(WebhookDeliveryRow, "wh-stuck").status == "delivered"
    assert db.get(WebhookDeliveryRow, "wh-stuck").attempt_count == 2


def test_pf_m5_scheduler_loop_renews_lease_and_aborts_on_loss(db_session, monkeypatch):
    db, _ = db_session
    lease_calls: list[int] = []
    webhook_called = False

    def fake_acquire(_db, **_kwargs):
        lease_calls.append(1)
        # Succeed for initial + 2nd phase, lose lease before retention_purges (3rd call)
        return len(lease_calls) <= 2

    def fake_webhooks(_db, **_kwargs):
        nonlocal webhook_called
        webhook_called = True
        return {"processed": 0}

    monkeypatch.setattr(
        "autopilot_platform.platform.ops.scheduler_lock.try_acquire_scheduler_lease",
        fake_acquire,
    )
    monkeypatch.setattr(
        "autopilot_platform.platform.ops.webhook_outbox.process_pending_webhooks",
        fake_webhooks,
    )

    scheduler_loop._run_tick(db)
    assert len(lease_calls) == 3
    assert webhook_called is False


def test_pf_m5_active_references_exists_queries(db_session):
    db, _ = db_session
    now = utcnow()
    db.add(
        ArtifactRow(
            id="art-ref",
            name="art",
            filename="a.zip",
            stored_path="/tmp/a.zip",
            extract_path="/tmp/a",
            size_bytes=10,
            project_id="p1",
        )
    )
    db.add(
        AppBuildRow(
            id="bld-ref",
            name="bld",
            filename="a.apk",
            platform="android",
            stored_path="/tmp/a.apk",
            size_bytes=10,
            project_id="p1",
        )
    )
    # Terminal job -> not active
    db.add(
        JobRow(
            id="j-done",
            name="done",
            status=JobStatus.SUCCEEDED.value,
            project_dir="/tmp/a",
            artifact_id="art-ref",
            app_build_id="bld-ref",
            project_id="p1",
            platform="android",
            created_at=now,
            updated_at=now,
        )
    )
    db.commit()
    assert _artifact_has_active_references(db, "art-ref") is False
    assert _app_build_has_active_references(db, "bld-ref") is False

    # Cancelled job still holding a busy device -> active!
    db.add(
        JobRow(
            id="j-canc",
            name="canc",
            status=JobStatus.CANCELLED.value,
            project_dir="/tmp/a",
            artifact_id="art-ref",
            app_build_id="bld-ref",
            project_id="p1",
            platform="android",
            created_at=now,
            updated_at=now,
        )
    )
    db.add(
        DeviceRow(
            id="dev-1",
            runner_id="r1",
            udid="udid-1",
            platform="android",
            busy_job_id="j-canc",
        )
    )
    db.commit()
    assert _artifact_has_active_references(db, "art-ref") is True
    assert _app_build_has_active_references(db, "bld-ref") is True


# ---------------------------------------------------------------------------
# PF-M7: Clean up superseded report/evidence versions after DB commit
# ---------------------------------------------------------------------------


def test_pf_m7_cleanup_superseded_report_and_evidence_versions(db_session, tmp_path, monkeypatch):
    db, _ = db_session
    rep_root = tmp_path / "reports"
    monkeypatch.setattr(report_storage, "reports_root", lambda: rep_root)

    now = utcnow()
    job = JobRow(
        id="job-rep-1",
        name="rep",
        status=JobStatus.RUNNING.value,
        runner_id="r-1",
        claimed_at=now,
        project_dir="/tmp/p",
        project_id="p1",
        platform="android",
        created_at=now,
        updated_at=now,
    )
    db.add(job)
    db.commit()

    # Upload HTML v1 then v2
    report_storage.store_job_report(
        db, job.id, data=b"<html>v1</html>", filename="report.html", runner_id="r-1", claimed_at=now
    )
    db.refresh(job)
    html_v1 = Path(job.report.stored_path)
    assert html_v1.is_file()

    report_storage.store_job_report(
        db, job.id, data=b"<html>v2</html>", filename="report.html", runner_id="r-1", claimed_at=now
    )
    db.refresh(job)
    html_v2 = Path(job.report.stored_path)
    assert html_v2.is_file()
    assert not html_v1.exists()

    # Upload result.json v1 then v2
    res_v1_bytes = json.dumps({"suite": {"passed": 1, "failed": 0, "total": 1, "duration_ms": 10}, "cases": []}).encode()
    res_v2_bytes = json.dumps({"suite": {"passed": 2, "failed": 0, "total": 2, "duration_ms": 20}, "cases": []}).encode()
    report_storage.store_job_report(
        db, job.id, data=res_v1_bytes, filename="result.json", runner_id="r-1", claimed_at=now
    )
    db.refresh(job)
    json_v1 = Path(job.report.result_json_path)
    assert json_v1.is_file()

    report_storage.store_job_report(
        db, job.id, data=res_v2_bytes, filename="result.json", runner_id="r-1", claimed_at=now
    )
    db.refresh(job)
    json_v2 = Path(job.report.result_json_path)
    assert json_v2.is_file()
    assert not json_v1.exists()

    # Upload evidence.zip v1 then v2
    ev_v1_zip = _make_zip_bytes({"evidence/a.png": b"png1"})
    ev_v2_zip = _make_zip_bytes({"evidence/b.png": b"png2"})
    report_storage.store_job_report(
        db, job.id, data=ev_v1_zip, filename="evidence.zip", runner_id="r-1", claimed_at=now
    )
    db.refresh(job)
    ev_v1 = Path(job.report.evidence_path)
    assert ev_v1.is_dir()

    report_storage.store_job_report(
        db, job.id, data=ev_v2_zip, filename="evidence.zip", runner_id="r-1", claimed_at=now
    )
    db.refresh(job)
    ev_v2 = Path(job.report.evidence_path)
    assert ev_v2.is_dir()
    assert not ev_v1.exists()
    # Current HTML and JSON are still intact
    assert html_v2.is_file()
    assert json_v2.is_file()


# ---------------------------------------------------------------------------
# PF-M8: S3 artifact extract_path re-materialization + atomic temp-dir swap
# ---------------------------------------------------------------------------


class _FakeS3Client:
    def __init__(self) -> None:
        self.objects: dict[tuple[str, str], bytes] = {}

    def put_object(self, *, Bucket: str, Key: str, Body: bytes, ContentType: str = "") -> None:
        self.objects[(Bucket, Key)] = bytes(Body)

    def upload_file(self, Filename: str, Bucket: str, Key: str, ExtraArgs: dict | None = None) -> None:
        self.objects[(Bucket, Key)] = Path(Filename).read_bytes()

    def download_file(self, Bucket: str, Key: str, Filename: str) -> None:
        data = self.objects[(Bucket, Key)]
        Path(Filename).write_bytes(data)

    def delete_object(self, *, Bucket: str, Key: str) -> None:
        self.objects.pop((Bucket, Key), None)


def test_pf_m8_s3_atomic_swap_and_on_demand_rematerialization(db_session, tmp_path, monkeypatch):
    db, _ = db_session
    art_root = tmp_path / "artifacts"
    monkeypatch.setattr(artifact_storage, "artifacts_root", lambda: art_root)
    reset_artifact_store()

    fake_s3 = _FakeS3Client()
    store = S3ArtifactStore.__new__(S3ArtifactStore)
    store._bucket = "test-bucket"
    store._prefix = "artifacts/"
    store._s3 = fake_s3
    store._cache = art_root / "_s3_cache"
    store._cache.mkdir(parents=True, exist_ok=True)

    # 1) Upload v1 with stale.txt, then overwrite same artifact_id with v2 (only fresh.txt).
    # Atomic swap must ensure stale.txt is gone!
    z1 = _make_zip_bytes({"stale.txt": "old"})
    uri1, extract1 = store.put_zip("art-s3-1", z1)
    assert (Path(extract1) / "stale.txt").is_file()

    z2 = _make_zip_bytes({"fresh.txt": "new"})
    uri2, extract2 = store.put_zip("art-s3-1", z2)
    assert uri2 == uri1
    assert (Path(extract2) / "fresh.txt").is_file()
    assert not (Path(extract2) / "stale.txt").exists()

    # 2) Simulate LRU cache eviction / another replica where local cache is completely gone.
    shutil.rmtree(store._cache / "art-s3-1")
    assert not Path(extract2).exists()

    # Wire create_job to use this S3 store and verify on-demand re-materialization
    monkeypatch.setattr(artifact_storage, "get_artifact_store", lambda: store)

    db.add(OrganizationRow(id="org-s3", name="Org S3"))
    db.add(ProjectRow(id="proj-s3", name="Proj S3", org_id="org-s3"))
    art_row = ArtifactRow(
        id="art-s3-1",
        name="art-s3",
        filename="p.zip",
        stored_path=uri2,
        extract_path=extract2,
        size_bytes=len(z2),
        uploaded_by="root",
        project_id="proj-s3",
    )
    db.add(art_row)
    db.commit()

    out = jobs_lifecycle.create_job(
        db,
        JobCreate(
            name="s3-job",
            artifact_id="art-s3-1",
            project_id="proj-s3",
            platform="web",
        ),
    )
    assert Path(out.project_dir).is_dir()
    assert (Path(out.project_dir) / "fresh.txt").read_text(encoding="utf-8") == "new"


def test_pf_m8_local_ensure_extracted_rematerializes_from_zip(tmp_path, monkeypatch):
    art_root = tmp_path / "local_artifacts"
    monkeypatch.setattr(artifact_storage, "artifacts_root", lambda: art_root)
    z = _make_zip_bytes({"hello.txt": "world"})
    uri, extract = LocalArtifactStore.put_zip("art-loc-1", z)
    shutil.rmtree(extract)
    assert not Path(extract).exists()

    restored = LocalArtifactStore.ensure_extracted("art-loc-1", uri, extract)
    assert Path(restored).is_dir()
    assert (Path(restored) / "hello.txt").read_text(encoding="utf-8") == "world"
