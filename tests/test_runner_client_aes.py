"""End-to-end tests for Runner PlatformClient with enforced AES-256-GCM transport."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from autopilot_platform.core.aes_transport import (
    get_aes_policy_store,
    get_aes_session_key_store,
)
from autopilot_platform.core.constants import DEFAULT_API_TOKEN
from autopilot_platform.core.schemas import (
    HeartbeatIn,
    JobResultIn,
    RunnerRegister,
)
from autopilot_platform.platform.api.security import reset_handshake_rate_limit
from autopilot_platform.platform.app import create_app
from autopilot_platform.platform.core.db import session_factory
from autopilot_platform.platform.core.models import UserRow
from autopilot_platform.platform.core.security import create_access_token, hash_password
from autopilot_platform.platform.ops.runtime_config import reload_runtime_config
from autopilot_platform.runner.client import PlatformClient


@pytest.fixture()
def platform_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("MC_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("MC_SCHEDULE_ENABLED", "0")
    monkeypatch.setenv("MC_ALLOW_LEGACY_TOKEN_ADMIN", "1")
    monkeypatch.delenv("AP_AES_TRANSPORT_ENABLED", raising=False)
    monkeypatch.delenv("AP_AES_TRANSPORT_ENFORCE_REQUIRED", raising=False)
    monkeypatch.delenv("AP_AES_TRANSPORT_WHITELIST_PATHS", raising=False)
    monkeypatch.delenv("AP_AES_TRANSPORT_ENCRYPTED_PATHS", raising=False)
    monkeypatch.delenv("AP_AES_HANDSHAKE_RATE_LIMIT", raising=False)
    monkeypatch.delenv("REDIS_URL", raising=False)
    monkeypatch.delenv("MC_REDIS_URL", raising=False)

    reload_runtime_config()
    policy_store = get_aes_policy_store()
    key_store = get_aes_session_key_store()
    policy_store.reset_from_env()
    key_store.clear()
    reset_handshake_rate_limit()

    db_path = tmp_path / "test_runner_aes.db"
    app = create_app(database_url=f"sqlite:///{db_path}")

    factory = session_factory()
    assert factory is not None
    with factory() as db:
        admin = UserRow(
            username="runner_aes_admin",
            password_hash=hash_password("AdminPass123!"),
            role="admin",
        )
        db.add(admin)
        db.commit()
        admin_token = create_access_token(
            sub=str(admin.id), username=admin.username, role=admin.role
        )

    admin_client = TestClient(app)
    try:
        yield {
            "app": app,
            "admin_client": admin_client,
            "admin_headers": {"Authorization": f"Bearer {admin_token}"},
        }
    finally:
        admin_client.close()
        policy_store.reset_from_env()
        key_store.clear()
        reset_handshake_rate_limit()
        reload_runtime_config()


def test_runner_client_end_to_end_with_enforced_aes_on_jobs(
    platform_env: dict[str, Any],
    tmp_path: Path,
) -> None:
    app = platform_env["app"]
    admin_client: TestClient = platform_env["admin_client"]
    admin_headers: dict[str, str] = platform_env["admin_headers"]

    # Create an org + project + queued HTTP job before enabling AES enforcement
    org_resp = admin_client.post(
        "/api/v1/orgs",
        headers=admin_headers,
        json={"id": "aes-runner-org", "name": "AES Runner Org"},
    )
    assert org_resp.status_code in (200, 201), org_resp.text
    org_id = org_resp.json()["id"]

    proj_resp = admin_client.post(
        "/api/v1/projects",
        headers=admin_headers,
        json={"id": "aes-runner-proj", "name": "AES Runner Project", "org_id": org_id},
    )
    assert proj_resp.status_code in (200, 201), proj_resp.text

    proj_dir = tmp_path / "proj"
    proj_dir.mkdir(parents=True, exist_ok=True)
    job_resp = admin_client.post(
        "/api/v1/jobs",
        headers=admin_headers,
        json={
            "name": "aes-runner-e2e-job",
            "project_id": "aes-runner-proj",
            "platform": "http",
            "suite": "smoke",
            "project_dir": str(proj_dir),
        },
    )
    assert job_resp.status_code in (200, 201), job_resp.text
    job_id = job_resp.json()["id"]

    # Enable AES transport + enforce_required with /api/v1/jobs/* and /api/v1/runners/*
    policy_store = get_aes_policy_store()
    updated = policy_store.update_policy(
        enabled=True,
        enforce_required=True,
        encrypted_paths=[
            "/api/v1/jobs",
            "/api/v1/jobs/*",
            "/api/v1/runners/*",
        ],
    )
    assert updated.enabled is True
    assert updated.enforce_required is True

    # Confirm plaintext POST to /api/v1/jobs/claim is rejected with 400 AES_ENCRYPTION_REQUIRED
    plain_claim = admin_client.post(
        "/api/v1/jobs/claim",
        headers={"X-API-Token": DEFAULT_API_TOKEN},
        params={"runner_id": "runner-plain-check"},
    )
    assert plain_claim.status_code == 400
    assert plain_claim.json()["code"] == "AES_ENCRYPTION_REQUIRED"

    # Now exercise Runner PlatformClient against the real FastAPI TestClient
    runner_http = TestClient(app, headers={"X-API-Token": DEFAULT_API_TOKEN})
    runner = PlatformClient(
        "http://testserver",
        token=DEFAULT_API_TOKEN,
        client=runner_http,
    )
    try:
        runner_id = "runner-aes-e2e-1"

        # 1. Register: reactive 400 AES_ENCRYPTION_REQUIRED -> ECDH handshake -> encrypted retry
        reg_out = runner.register(
            RunnerRegister(
                runner_id=runner_id,
                hostname="aes-host",
                capabilities=["http"],
            )
        )
        assert reg_out["runner_id"] == runner_id
        assert runner._aes.is_active is True
        first_key_id = runner._aes.key_id

        # 2. Heartbeat: proactively encrypted
        hb_out = runner.heartbeat(
            HeartbeatIn(runner_id=runner_id, inventory=[], devices=[])
        )
        assert hb_out.get("ok") is True or hb_out.get("runner_id") == runner_id
        assert runner._aes.key_id == first_key_id

        # 3. Claim (bodyless POST to /api/v1/jobs/claim): proactively encrypted
        claimed = runner.claim(runner_id)
        assert claimed is not None
        assert claimed.id == job_id

        # 4. Mark running (bodyless POST to /api/v1/jobs/{id}/running)
        running = runner.mark_running(job_id, runner_id, claimed_at=claimed.claimed_at)
        assert running.status == "running"

        # 5. Simulate server session key expiry -> 400 AES_INVALID_KEY -> auto re-handshake
        get_aes_session_key_store().clear()
        log_out = runner.append_job_log(
            job_id,
            runner_id,
            "encrypted log line\n",
            claimed_at=claimed.claimed_at,
        )
        assert isinstance(log_out, dict)
        assert runner._aes.key_id != first_key_id

        # 6. Complete job with JSON payload
        completed = runner.complete(
            job_id,
            runner_id,
            JobResultIn(
                status="succeeded",
                total=1,
                passed=1,
                failed=0,
                duration_ms=120,
            ),
            claimed_at=claimed.claimed_at,
        )
        assert completed.id == job_id
        assert completed.status == "succeeded"
    finally:
        runner.close()


def test_runner_client_zero_overhead_when_aes_disabled(
    platform_env: dict[str, Any],
) -> None:
    app = platform_env["app"]
    runner_http = TestClient(app, headers={"X-API-Token": DEFAULT_API_TOKEN})
    runner = PlatformClient(
        "http://testserver",
        token=DEFAULT_API_TOKEN,
        client=runner_http,
    )
    try:
        reg_out = runner.register(
            RunnerRegister(
                runner_id="runner-plain-1",
                hostname="plain-host",
                capabilities=["http"],
            )
        )
        assert reg_out["runner_id"] == "runner-plain-1"
        assert runner._aes.is_active is False
        assert runner._aes.key_id == ""
    finally:
        runner.close()
