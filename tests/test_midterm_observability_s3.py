"""Tests for Golden-Signals observability metrics and S3/MinIO job-log archival."""

from __future__ import annotations

import logging
import sys
import types
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from autopilot_platform.core.constants import JobStatus
from autopilot_platform.platform.app import create_app
from autopilot_platform.platform.artifacts import report_object_store
from autopilot_platform.platform.core import db as db_mod
from autopilot_platform.platform.core import metrics
from autopilot_platform.platform.core.models import JobRow, utcnow
from autopilot_platform.platform.services.execution.jobs import logs as job_logs
from autopilot_platform.platform.services.remote.hub import get_remote_socket_hub


@pytest.fixture(autouse=True)
def _clean_state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("MC_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("MC_DATABASE_URL", f"sqlite:///{(tmp_path / 'test.db').as_posix()}")
    monkeypatch.setenv("MC_METRICS_ENABLED", "1")
    monkeypatch.delenv("MC_STORAGE", raising=False)
    monkeypatch.delenv("MC_S3_BUCKET", raising=False)
    monkeypatch.delenv("MC_S3_ENDPOINT_URL", raising=False)
    monkeypatch.delenv("MC_S3_REGION", raising=False)
    monkeypatch.delenv("MC_S3_PREFIX", raising=False)
    monkeypatch.delenv("MC_DB_SLOW_QUERY_MS", raising=False)
    metrics.reset_for_tests()
    db_mod.reset_engine()
    report_object_store.reset_report_object_store()
    yield
    metrics.reset_for_tests()
    db_mod.reset_engine()
    report_object_store.reset_report_object_store()


def test_http_path_normalization_and_red_histogram():
    assert (
        metrics.normalize_http_path(
            "/api/v1/jobs/550e8400-e29b-41d4-a716-446655440000/logs?tail=100"
        )
        == "/api/v1/jobs/:id/logs"
    )
    assert (
        metrics.normalize_http_path(
            "/api/v1/artifacts/0123456789abcdef0123456789abcdef/download"
        )
        == "/api/v1/artifacts/:id/download"
    )
    assert metrics.normalize_http_path("/api/v1/runs/12345") == "/api/v1/runs/:id"
    assert metrics.normalize_http_path("/health") == "/health"

    metrics.observe_http_request(
        "get", "/api/v1/jobs/550e8400-e29b-41d4-a716-446655440000", 200, 0.03
    )
    metrics.observe_http_request(
        "GET", "/api/v1/jobs/deadbeefcafebabe", 404, 0.6
    )

    body = metrics.render_prometheus(None)
    assert 'mc_http_requests_total{method="GET",path="/api/v1/jobs/:id",status_class="2xx"} 1.0' in body
    assert 'mc_http_requests_total{method="GET",path="/api/v1/jobs/:id",status_class="4xx"} 1.0' in body
    assert "# TYPE mc_http_request_duration_seconds histogram" in body
    assert 'mc_http_request_duration_seconds_bucket{le="0.01",method="GET",path="/api/v1/jobs/:id"} 0' in body
    assert 'mc_http_request_duration_seconds_bucket{le="0.05",method="GET",path="/api/v1/jobs/:id"} 1' in body
    assert 'mc_http_request_duration_seconds_bucket{le="0.5",method="GET",path="/api/v1/jobs/:id"} 1' in body
    assert 'mc_http_request_duration_seconds_bucket{le="1.0",method="GET",path="/api/v1/jobs/:id"} 2' in body
    assert 'mc_http_request_duration_seconds_bucket{le="+Inf",method="GET",path="/api/v1/jobs/:id"} 2' in body
    assert 'mc_http_request_duration_seconds_count{method="GET",path="/api/v1/jobs/:id"} 2' in body


def test_metrics_endpoint_golden_signals(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture):
    app = create_app()
    with TestClient(app) as client:
        # 1. Trigger HTTP RED metrics through RequestContextMiddleware
        r_health = client.get("/health")
        assert r_health.status_code == 200
        client.get("/api/v1/jobs/550e8400-e29b-41d4-a716-446655440000")

        # 2. Trigger slow-query counter and warning log
        monkeypatch.setenv("MC_DB_SLOW_QUERY_MS", "0")
        factory = db_mod.session_factory()
        assert factory is not None
        db_logger = logging.getLogger("autopilot_platform.platform.db")
        db_logger.addHandler(caplog.handler)
        try:
            with caplog.at_level(logging.WARNING, logger="autopilot_platform.platform.db"):
                with factory() as session:
                    session.execute(text("SELECT 1")).scalar()
        finally:
            db_logger.removeHandler(caplog.handler)
        assert any("Slow DB query" in rec.message for rec in caplog.records)
        monkeypatch.setenv("MC_DB_SLOW_QUERY_MS", "500")

        # 3. Insert a pending job aged 45 seconds for queue-lag gauge
        with factory() as session:
            session.add(
                JobRow(
                    id="job-lag-test-1",
                    name="lag-check",
                    status=JobStatus.PENDING.value,
                    project_dir="",
                    project_id="proj-1",
                    platform="android",
                    created_at=utcnow() - timedelta(seconds=45),
                    updated_at=utcnow() - timedelta(seconds=45),
                )
            )
            session.commit()

        # 4. Populate fake active WebSocket sessions & peers on hub
        hub = get_remote_socket_hub()
        sessions_map: dict[str, dict[str, Any]] = getattr(hub, "_sessions")
        sessions_map["sess-1"] = {"p1": object(), "p2": object()}
        sessions_map["sess-2"] = {"p3": object()}
        try:
            resp = client.get("/metrics")
        finally:
            sessions_map.pop("sess-1", None)
            sessions_map.pop("sess-2", None)

        assert resp.status_code == 200
        text_out = resp.text

        # HTTP RED
        assert 'mc_http_requests_total{method="GET",path="/health",status_class="2xx"}' in text_out
        assert 'path="/api/v1/jobs/:id"' in text_out
        assert "mc_http_request_duration_seconds_bucket" in text_out

        # Slow-query counter
        assert "mc_db_slow_queries_total" in text_out
        slow_lines = [
            ln for ln in text_out.splitlines() if ln.startswith("mc_db_slow_queries_total ")
        ]
        assert slow_lines and float(slow_lines[0].split()[-1]) >= 1.0

        # Queue lag gauge
        lag_lines = [
            ln
            for ln in text_out.splitlines()
            if ln.startswith("mc_job_queue_oldest_pending_seconds ")
        ]
        assert lag_lines and float(lag_lines[0].split()[-1]) >= 40.0

        # Active WS gauges
        assert "mc_remote_ws_sessions 2.0" in text_out
        assert "mc_remote_ws_peers 3.0" in text_out


def test_db_pool_gauges_emitted_when_pool_supports_stats():
    class _FakePool:
        def size(self) -> int:
            return 10

        def checkedout(self) -> int:
            return 3

        def overflow(self) -> int:
            return 1

    class _FakeBind:
        pool = _FakePool()

    class _FakeSession:
        def get_bind(self) -> Any:
            return _FakeBind()

    lines = metrics._db_pool_gauge_lines(_FakeSession())  # type: ignore[arg-type]
    rendered = "\n".join(lines)
    assert "mc_db_pool_size 10.0" in rendered
    assert "mc_db_pool_checkedout 3.0" in rendered
    assert "mc_db_pool_overflow 1.0" in rendered


def test_report_object_store_local_noop(tmp_path: Path):
    src = tmp_path / "sample.txt"
    src.write_text("hello", encoding="utf-8")
    assert report_object_store.put_job_blob("job_logs", "job-1", "job-1.log", src) is None
    assert report_object_store.put_job_blob("reports", "job-1", "report.html", b"<html/>") is None
    dest = tmp_path / "downloaded.txt"
    assert report_object_store.get_job_blob("job_logs", "job-1", "job-1.log", dest) is False
    assert not dest.exists()


def test_report_object_store_s3_mirror_and_job_log_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    objects: dict[tuple[str, str], bytes] = {}
    client_calls: list[dict[str, Any]] = []

    class _FakeS3Client:
        def put_object(self, *, Bucket: str, Key: str, Body: bytes) -> None:
            objects[(Bucket, Key)] = bytes(Body)

        def upload_file(self, filename: str, bucket: str, key: str) -> None:
            objects[(bucket, key)] = Path(filename).read_bytes()

        def download_file(self, bucket: str, key: str, filename: str) -> None:
            if (bucket, key) not in objects:
                raise FileNotFoundError(f"missing {bucket}/{key}")
            Path(filename).write_bytes(objects[(bucket, key)])

        def head_object(self, *, Bucket: str, Key: str) -> dict[str, Any]:
            if (Bucket, Key) not in objects:
                err = RuntimeError("404 Not Found")
                err.response = {  # type: ignore[attr-defined]
                    "Error": {"Code": "404"},
                    "ResponseMetadata": {"HTTPStatusCode": 404},
                }
                raise err
            return {"ContentLength": len(objects[(Bucket, Key)])}

        def delete_object(self, *, Bucket: str, Key: str) -> None:
            objects.pop((Bucket, Key), None)

    fake_boto3 = types.ModuleType("boto3")

    def _fake_client(service: str, **kwargs: Any) -> _FakeS3Client:
        assert service == "s3"
        client_calls.append(kwargs)
        return _FakeS3Client()

    fake_boto3.client = _fake_client  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "boto3", fake_boto3)

    monkeypatch.setenv("MC_STORAGE", "s3")
    monkeypatch.setenv("MC_S3_BUCKET", "mc-test-bucket")
    monkeypatch.setenv("MC_S3_ENDPOINT_URL", "http://minio.local:9000")
    monkeypatch.setenv("MC_S3_REGION", "us-east-1")
    monkeypatch.setenv("MC_S3_PREFIX", "ap-prefix/")
    report_object_store.reset_report_object_store()

    # Direct bytes put/get
    uri = report_object_store.put_job_blob("reports", "job-42", "index.html", b"<h1>ok</h1>")
    assert uri == "s3://mc-test-bucket/ap-prefix/reports/job-42/index.html"
    assert client_calls == [{"endpoint_url": "http://minio.local:9000", "region_name": "us-east-1"}]
    dest = tmp_path / "restored" / "index.html"
    assert report_object_store.get_job_blob("reports", "job-42", "index.html", dest) is True
    assert dest.read_bytes() == b"<h1>ok</h1>"
    assert (
        report_object_store.get_job_blob("reports", "job-42", "missing.html", tmp_path / "m.html")
        is False
    )

    # Job logs S3 mirror on write + fallback on read when local file is missing
    res = job_logs.append_job_log("job-s3-1", "line-1\nline-2\n")
    assert res["stored"] is True
    expected_key = ("mc-test-bucket", "ap-prefix/job_logs/job-s3-1/job-s3-1.log")
    assert expected_key in objects

    local_log = job_logs.job_log_path("job-s3-1")
    assert local_log.is_file()
    local_log.unlink()
    assert not local_log.is_file()

    # Fallback on another replica restores local file and returns exact text
    content, meta = job_logs.read_job_log("job-s3-1")
    assert content == "line-1\nline-2\n"
    assert meta["job_id"] == "job-s3-1"
    assert local_log.is_file()

    # Cross-replica append: when local file is absent, append restores prior S3 lines first
    local_log.unlink()
    assert not local_log.is_file()
    res_append = job_logs.append_job_log("job-s3-1", "line-3\n")
    assert res_append["stored"] is True
    content_after, _ = job_logs.read_job_log("job-s3-1")
    assert content_after == "line-1\nline-2\nline-3\n"

    # Deleting job log removes both local file and S3 blob so it cannot be resurrected
    assert job_logs.delete_job_log("job-s3-1") is True
    assert not local_log.is_file()
    assert expected_key not in objects
    # Second delete returns False (head_object sees 404, does not inflate purge count)
    assert job_logs.delete_job_log("job-s3-1") is False
    assert job_logs.job_log_exists("job-s3-1") is False
    with pytest.raises(FileNotFoundError):
        job_logs.read_job_log("job-s3-1")
