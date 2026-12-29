"""短期生产加固回归测试：安全响应头、健康/就绪探针、JUnit XML、审计导出、调度 GC、DB/S3 配置。"""

from __future__ import annotations

import csv
import io
import json
import os
import sys
import types
import xml.etree.ElementTree as ET
from datetime import timedelta
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient

from autopilot_platform.core.constants import DEFAULT_API_TOKEN
from autopilot_platform.platform.app import DEFAULT_CSP_POLICY, create_app
from autopilot_platform.platform.artifacts.storage import evict_s3_cache
from autopilot_platform.platform.core import db as db_mod
from autopilot_platform.platform.core import settings as settings_mod
from autopilot_platform.platform.core.models import (
    AppBuildRow,
    ArtifactRow,
    JobRow,
    ReportRow,
    new_id,
    utcnow,
)
from autopilot_platform.platform.ops import audit as audit_svc
from autopilot_platform.platform.ops.scheduler_loop import _run_tick
from autopilot_platform.platform.services.reports.junit_export import (
    build_junit_xml_from_result,
)

ADMIN_HEADERS = {"X-API-Token": DEFAULT_API_TOKEN}


def _make_client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    monkeypatch.setenv("MC_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("MC_REPORTS_DIR", str(tmp_path / "reports"))
    monkeypatch.setenv("MC_ARTIFACTS_DIR", str(tmp_path / "artifacts"))
    monkeypatch.setenv("MC_APP_BUILDS_DIR", str(tmp_path / "app_builds"))
    monkeypatch.setenv("MC_SCHEDULE_ENABLED", "0")
    db_file = tmp_path / "test.db"
    app = create_app(database_url=f"sqlite:///{db_file.as_posix()}")
    return TestClient(app)


# ---------------------------------------------------------------------------
# 1. HTTP Security Headers Middleware
# ---------------------------------------------------------------------------


def test_security_headers_baseline_and_hsts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("MC_CSP_POLICY", raising=False)
    client = _make_client(tmp_path, monkeypatch)

    resp = client.get("/healthz")
    assert resp.status_code == 200
    assert resp.headers["x-content-type-options"] == "nosniff"
    assert resp.headers["x-frame-options"] == "DENY"
    assert resp.headers["referrer-policy"] == "strict-origin-when-cross-origin"
    assert resp.headers["permissions-policy"] == "camera=(), microphone=(), geolocation=()"
    assert resp.headers["content-security-policy"] == DEFAULT_CSP_POLICY
    assert "strict-transport-security" not in resp.headers

    # HTTPS via X-Forwarded-Proto enables HSTS
    resp_https = client.get("/healthz", headers={"X-Forwarded-Proto": "https"})
    assert resp_https.status_code == 200
    assert (
        resp_https.headers["strict-transport-security"]
        == "max-age=31536000; includeSubDomains"
    )


def test_security_headers_csp_override_and_opt_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _make_client(tmp_path, monkeypatch)

    monkeypatch.setenv("MC_CSP_POLICY", "default-src 'self'; img-src *")
    r_custom = client.get("/healthz")
    assert r_custom.headers["content-security-policy"] == "default-src 'self'; img-src *"

    monkeypatch.setenv("MC_CSP_POLICY", "off")
    r_off = client.get("/healthz")
    assert "content-security-policy" not in r_off.headers


def test_security_headers_do_not_override_route_headers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("MC_CSP_POLICY", raising=False)

    from fastapi import FastAPI
    from fastapi.responses import PlainTextResponse

    from autopilot_platform.platform.app import SecurityHeadersMiddleware

    sub = FastAPI()
    sub.add_middleware(SecurityHeadersMiddleware)

    @sub.get("/_test_custom_sec_hdrs")
    def _custom():
        return PlainTextResponse(
            "ok",
            headers={
                "Referrer-Policy": "no-referrer",
                "Content-Security-Policy": "default-src 'none'",
            },
        )

    client = TestClient(sub)
    r = client.get("/_test_custom_sec_hdrs")
    assert r.status_code == 200
    assert r.headers["referrer-policy"] == "no-referrer"
    assert r.headers["content-security-policy"] == "default-src 'none'"
    assert r.headers["x-content-type-options"] == "nosniff"
    assert r.headers["x-frame-options"] == "DENY"


def test_security_headers_html_report_csp(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("MC_CSP_POLICY", raising=False)

    from fastapi import FastAPI
    from fastapi.responses import HTMLResponse, JSONResponse

    from autopilot_platform.platform.app import (
        REPORT_HTML_CSP_POLICY,
        SecurityHeadersMiddleware,
    )

    sub = FastAPI()
    sub.add_middleware(SecurityHeadersMiddleware)

    @sub.get("/api/v1/jobs/{job_id}/report")
    def _report(job_id: str, fmt: str = "html"):
        if fmt == "json":
            return JSONResponse({"job_id": job_id})
        return HTMLResponse("<html><script>console.log(1)</script></html>")

    client = TestClient(sub)
    r_html = client.get("/api/v1/jobs/job-123/report")
    assert r_html.status_code == 200
    assert r_html.headers["content-security-policy"] == REPORT_HTML_CSP_POLICY
    assert r_html.headers["x-frame-options"] == "SAMEORIGIN"

    r_json = client.get("/api/v1/jobs/job-123/report?fmt=json")
    assert r_json.status_code == 200
    assert r_json.headers["content-security-policy"] == DEFAULT_CSP_POLICY
    assert r_json.headers["x-frame-options"] == "DENY"


# ---------------------------------------------------------------------------
# 2. /healthz & /readyz Probes
# ---------------------------------------------------------------------------


def test_healthz_and_readyz_healthy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _make_client(tmp_path, monkeypatch)

    r_legacy = client.get("/health")
    assert r_legacy.status_code == 200
    assert r_legacy.json()["status"] == "ok"

    r_hz = client.get("/healthz")
    assert r_hz.status_code == 200
    hz_body = r_hz.json()
    assert hz_body["status"] == "ok"
    assert hz_body["platform_boot_id"]

    r_rz = client.get("/readyz")
    assert r_rz.status_code == 200
    rz_body = r_rz.json()
    assert rz_body["status"] == "ready"
    assert rz_body["checks"]["database"] == "ok"
    assert rz_body["checks"]["storage"] == "ok"


def test_readyz_degraded_returns_503(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _make_client(tmp_path, monkeypatch)

    monkeypatch.setattr(db_mod, "session_factory", lambda: None)
    r_rz = client.get("/readyz")
    assert r_rz.status_code == 503
    body = r_rz.json()
    assert body["status"] == "not_ready"
    assert body["checks"]["database"].startswith("error:")


# ---------------------------------------------------------------------------
# 3. DB Pool & S3 Settings + Cache Eviction
# ---------------------------------------------------------------------------


def test_db_pool_and_s3_settings_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MC_DB_POOL_SIZE", "16")
    monkeypatch.setenv("MC_DB_MAX_OVERFLOW", "32")
    monkeypatch.setenv("MC_DB_POOL_RECYCLE", "900")
    monkeypatch.setenv("MC_DB_POOL_TIMEOUT", "45")
    monkeypatch.setenv("MC_S3_ENDPOINT_URL", "http://minio:9000")
    monkeypatch.setenv("MC_S3_REGION", "ap-southeast-1")
    monkeypatch.setenv("MC_S3_CACHE_MAX_MB", "512")

    assert settings_mod.db_pool_size() == 16
    assert settings_mod.db_max_overflow() == 32
    assert settings_mod.db_pool_recycle() == 900
    assert settings_mod.db_pool_timeout() == 45
    assert settings_mod.s3_endpoint_url() == "http://minio:9000"
    assert settings_mod.s3_region() == "ap-southeast-1"
    assert settings_mod.s3_cache_max_mb() == 512


def test_db_get_engine_passes_pool_args_for_non_sqlite(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict = {}

    def _fake_create_engine(url: str, **kwargs):
        captured["url"] = url
        captured["kwargs"] = kwargs
        return MagicMock()

    monkeypatch.setenv("MC_DB_POOL_SIZE", "12")
    monkeypatch.setenv("MC_DB_MAX_OVERFLOW", "24")
    monkeypatch.setenv("MC_DB_POOL_RECYCLE", "1200")
    monkeypatch.setenv("MC_DB_POOL_TIMEOUT", "25")
    monkeypatch.setattr(db_mod, "create_engine", _fake_create_engine)
    monkeypatch.setattr(db_mod, "sessionmaker", lambda **kw: MagicMock())

    try:
        db_mod.get_engine("postgresql+psycopg://user:pass@localhost:5432/ap")
    finally:
        db_mod._engine = None
        db_mod._SessionLocal = None

    assert captured["url"].startswith("postgresql+psycopg://")
    kw = captured["kwargs"]
    assert kw["pool_pre_ping"] is True
    assert kw["pool_size"] == 12
    assert kw["max_overflow"] == 24
    assert kw["pool_recycle"] == 1200
    assert kw["pool_timeout"] == 25


def test_s3_client_endpoint_region_and_cache_eviction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MC_ARTIFACTS_DIR", str(tmp_path / "artifacts"))
    monkeypatch.setenv("MC_APP_BUILDS_DIR", str(tmp_path / "app_builds"))
    monkeypatch.setenv("MC_S3_BUCKET", "test-bucket")
    monkeypatch.setenv("MC_S3_ENDPOINT_URL", "http://127.0.0.1:9000")
    monkeypatch.setenv("MC_S3_REGION", "us-east-1")

    client_calls: list[tuple[str, dict]] = []
    fake_boto3 = types.ModuleType("boto3")

    def _fake_client(service: str, **kwargs):
        client_calls.append((service, kwargs))
        return MagicMock()

    fake_boto3.client = _fake_client  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "boto3", fake_boto3)

    from autopilot_platform.platform.artifacts.app_build_storage import S3AppBuildStore
    from autopilot_platform.platform.artifacts.storage import S3ArtifactStore

    S3ArtifactStore()
    S3AppBuildStore()
    assert len(client_calls) == 2
    for service, kw in client_calls:
        assert service == "s3"
        assert kw["endpoint_url"] == "http://127.0.0.1:9000"
        assert kw["region_name"] == "us-east-1"

    # Eviction removes oldest entries first and preserves the newly cached entry
    cache = tmp_path / "s3_cache"
    cache.mkdir()
    old_dir = cache / "old-item"
    mid_dir = cache / "mid-item"
    new_dir = cache / "new-item"
    for idx, d in enumerate((old_dir, mid_dir, new_dir)):
        d.mkdir()
        f = d / "blob.bin"
        f.write_bytes(b"x" * (600 * 1024))  # 600 KB each (~1.8 MB total)
        ts = 1_700_000_000 + idx * 100
        os.utime(f, (ts, ts))
        os.utime(d, (ts, ts))

    evicted = evict_s3_cache(cache, max_mb=1, preserve_name="new-item")
    assert evicted >= 1
    assert not old_dir.exists()
    assert new_dir.exists()


# ---------------------------------------------------------------------------
# 4. Scheduler GC Wiring (purge_artifacts & purge_app_builds)
# ---------------------------------------------------------------------------


def test_scheduler_tick_runs_artifact_and_app_build_gc(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MC_ARTIFACT_RETENTION_DAYS", "7")
    monkeypatch.setenv("MC_APP_BUILD_RETENTION_DAYS", "7")
    _make_client(tmp_path, monkeypatch)

    factory = db_mod.session_factory()
    assert factory is not None
    with factory() as db:
        old_ts = utcnow() - timedelta(days=30)
        art_dir = tmp_path / "artifacts" / "old-art"
        art_dir.mkdir(parents=True, exist_ok=True)
        art_zip = art_dir / "project.zip"
        art_zip.write_bytes(b"PK\x05\x06" + b"\x00" * 18)
        db.add(
            ArtifactRow(
                id="old-art",
                name="old.zip",
                filename="old.zip",
                sha256="a" * 64,
                size_bytes=22,
                stored_path=str(art_zip),
                extract_path=str(art_dir),
                created_at=old_ts,
            )
        )
        ab_dir = tmp_path / "app_builds" / "old-build"
        ab_dir.mkdir(parents=True, exist_ok=True)
        ab_apk = ab_dir / "app.apk"
        ab_apk.write_bytes(b"dummy-apk")
        db.add(
            AppBuildRow(
                id="old-build",
                name="old.apk",
                filename="old.apk",
                platform="android",
                sha256="b" * 64,
                size_bytes=9,
                stored_path=str(ab_apk),
                created_at=old_ts,
            )
        )
        db.commit()

        _run_tick(db)

        assert db.get(ArtifactRow, "old-art") is None
        assert db.get(AppBuildRow, "old-build") is None


# ---------------------------------------------------------------------------
# 5. JUnit XML Report Export
# ---------------------------------------------------------------------------


def test_junit_xml_builder_and_api_endpoint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Unit test pure builder with passed, failed, skipped, flaky
    payload = {
        "suite": {"passed": 1, "failed": 1, "total": 3, "duration_ms": 2500},
        "cases": [
            {
                "name": "test_login",
                "classname": "auth.suite",
                "status": "passed",
                "duration_ms": 500,
                "flaky": True,
            },
            {
                "name": "test_checkout",
                "classname": "shop.suite",
                "status": "failed",
                "duration_ms": 1500,
                "error_message": "Expected 200 got 500",
                "fail_class": "http_error",
            },
            {
                "name": "test_optional",
                "status": "skipped",
                "duration_ms": 0,
                "skip_reason": "disabled",
            },
        ],
    }
    xml_bytes = build_junit_xml_from_result(payload, suite_name="nightly")
    root = ET.fromstring(xml_bytes)
    assert root.tag == "testsuites"
    suite = root.find("testsuite")
    assert suite is not None
    assert suite.attrib["tests"] == "3"
    assert suite.attrib["failures"] == "1"
    assert suite.attrib["skipped"] == "1"
    assert suite.attrib["time"] == "2.500"

    tcs = suite.findall("testcase")
    assert len(tcs) == 3
    flaky_prop = tcs[0].find("./properties/property[@name='flaky']")
    assert flaky_prop is not None and flaky_prop.attrib["value"] == "true"
    fail_el = tcs[1].find("failure")
    assert fail_el is not None and "Expected 200 got 500" in fail_el.attrib["message"]
    assert tcs[2].find("skipped") is not None

    # API test: both result.json and ReportRow fallback
    client = _make_client(tmp_path, monkeypatch)
    factory = db_mod.session_factory()
    assert factory is not None
    with factory() as db:
        job_id = new_id()
        res_dir = tmp_path / "reports" / job_id
        res_dir.mkdir(parents=True, exist_ok=True)
        res_file = res_dir / "result.json"
        res_file.write_text(json.dumps(payload), encoding="utf-8")
        db.add(JobRow(id=job_id, name="ci-job", status="failed", created_by="admin"))
        db.add(
            ReportRow(
                id=new_id(),
                job_id=job_id,
                result_json_path=str(res_file),
                passed=1,
                failed=1,
                total=3,
                duration_ms=2500,
            )
        )

        # Fallback job (ReportRow summary only, no result.json)
        fb_job_id = new_id()
        db.add(JobRow(id=fb_job_id, name="summary-only", status="succeeded", created_by="admin"))
        db.add(
            ReportRow(
                id=new_id(),
                job_id=fb_job_id,
                passed=2,
                failed=1,
                total=3,
                duration_ms=1200,
                summary="1 failed",
            )
        )
        db.commit()

    # Unauthenticated rejected
    r_unauth = client.get(f"/api/v1/jobs/{job_id}/report/junit.xml")
    assert r_unauth.status_code == 401

    r_ok = client.get(f"/api/v1/jobs/{job_id}/report/junit.xml", headers=ADMIN_HEADERS)
    assert r_ok.status_code == 200
    assert "application/xml" in r_ok.headers["content-type"]
    parsed = ET.fromstring(r_ok.content)
    assert parsed.find("testsuite") is not None
    assert parsed.find("testsuite").attrib["tests"] == "3"  # type: ignore[union-attr]

    r_fb = client.get(f"/api/v1/jobs/{fb_job_id}/report/junit.xml", headers=ADMIN_HEADERS)
    assert r_fb.status_code == 200
    fb_suite = ET.fromstring(r_fb.content).find("testsuite")
    assert fb_suite is not None
    assert fb_suite.attrib["tests"] == "3"
    assert fb_suite.attrib["failures"] == "1"


# ---------------------------------------------------------------------------
# 6. Audit Log CSV / JSONL Export & CSV Formula Neutralization
# ---------------------------------------------------------------------------


def test_audit_export_csv_formula_neutralization_and_jsonl(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _make_client(tmp_path, monkeypatch)
    factory = db_mod.session_factory()
    assert factory is not None
    with factory() as db:
        audit_svc.write_audit(
            db,
            action="test.formula",
            actor="=CMD|' /C calc'!A0",
            actor_kind="user",
            resource_type="job",
            resource_id="+1234",
            detail="@SUM(A1:A2)",
        )
        audit_svc.write_audit(
            db,
            action="test.formula",
            actor="alice",
            actor_kind="user",
            resource_type="job",
            resource_id="-999",
            detail="normal detail",
        )

    # Unauthenticated rejected
    assert client.get("/api/v1/audit/export").status_code == 401

    # CSV export with formula neutralization
    r_csv = client.get(
        "/api/v1/audit/export",
        params={"format": "csv", "action": "test.formula"},
        headers=ADMIN_HEADERS,
    )
    assert r_csv.status_code == 200
    assert "text/csv" in r_csv.headers["content-type"]
    rows = list(csv.DictReader(io.StringIO(r_csv.text)))
    assert len(rows) == 2
    by_res = {row["resource_id"]: row for row in rows}
    assert "'+1234" in by_res
    assert by_res["'+1234"]["actor"].startswith("'=")
    assert by_res["'+1234"]["detail"].startswith("'@")
    assert "'-999" in by_res
    assert by_res["'-999"]["actor"] == "alice"

    # JSONL export
    r_jsonl = client.get(
        "/api/v1/audit/export",
        params={"format": "jsonl", "action": "test.formula"},
        headers=ADMIN_HEADERS,
    )
    assert r_jsonl.status_code == 200
    assert "application/x-ndjson" in r_jsonl.headers["content-type"]
    lines = [json.loads(line) for line in r_jsonl.text.strip().splitlines()]
    assert len(lines) == 2
    assert {item["action"] for item in lines} == {"test.formula"}
