"""单元测试：平台任务失败报告 AI 归因与修复建议（P0-2）。"""

from __future__ import annotations

import json
import os
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

pytest.importorskip("fastapi")
pytest.importorskip("sqlalchemy")

from fastapi.testclient import TestClient

from autopilot_platform.platform.ai import ai_usage
from autopilot_platform.platform.ai.failure_triage import (
    CATEGORY_LABELS,
    classify_failure_deterministic,
    triage_job_failure,
)
from autopilot_platform.platform.app import create_app
from autopilot_platform.platform.core.db import reset_engine, session_factory
from autopilot_platform.platform.core.models import CaseRunRow, JobRow, ProjectRow
from autopilot_platform.platform.services.execution.jobs.logs import append_job_log

RUNNER_HEADERS = {"X-API-Token": "runner-triage-token"}


@pytest.mark.parametrize(
    ("failed_steps", "log_tail", "job_error", "expected_category"),
    [
        (
            [
                {
                    "case_name": "login_case",
                    "step_name": "click submit",
                    "keyword_id": "ui_click",
                    "error": "LocatorLookupError: 元素未找到 timeout waiting for selector #submit-btn",
                }
            ],
            "stale element reference while retrying click",
            "",
            "locator_stale",
        ),
        (
            [
                {
                    "case_name": "smoke_ios",
                    "step_name": "launch app",
                    "keyword_id": "app_launch",
                    "error": "WDA session closed: connection refused (503 Service Unavailable)",
                }
            ],
            "device_offline: tunnel disconnected during Appium command",
            "device_offline",
            "env_flaky",
        ),
        (
            [
                {
                    "case_name": "checkout_api",
                    "step_name": "assert order status",
                    "keyword_id": "http_assert_status",
                    "error": "AssertionError: status != 200, 预期 200 实际 500",
                }
            ],
            "verify_response failed: expected paid but got pending",
            "",
            "product_bug",
        ),
        (
            [
                {
                    "case_name": "import_users",
                    "step_name": "load fixture",
                    "keyword_id": "load_csv",
                    "error": "FileNotFoundError: missing test data users.csv (variable unresolved ${DATA_PATH})",
                }
            ],
            "HTTP 401 Unauthorized: token expired",
            "",
            "data_issue",
        ),
        (
            [
                {
                    "case_name": "dsl_case",
                    "step_name": "step 1",
                    "keyword_id": "custom_bad_kw",
                    "error": "unknown keyword: custom_bad_kw; TypeError: unexpected keyword argument 'foo'",
                }
            ],
            "ValueError: invalid param count",
            "",
            "script_error",
        ),
    ],
)
def test_classify_failure_deterministic_all_categories(
    failed_steps: list[dict[str, str]],
    log_tail: str,
    job_error: str,
    expected_category: str,
) -> None:
    res = classify_failure_deterministic(failed_steps, log_tail, job_error)
    assert res["category"] == expected_category
    assert res["category_label"] == CATEGORY_LABELS[expected_category]
    assert 0.5 <= res["confidence"] <= 1.0
    assert res["used_llm"] is False
    assert res["summary"]
    assert res["root_cause"]
    assert res["suggested_fix"]
    assert len(res["affected_steps"]) == 1
    assert len(res["evidence"]) >= 1


def test_classify_failure_deterministic_unknown() -> None:
    res = classify_failure_deterministic([], "all quiet", "")
    assert res["category"] == "unknown"
    assert res["category_label"] == CATEGORY_LABELS["unknown"]
    assert res["confidence"] == pytest.approx(0.2)
    assert res["used_llm"] is False


@pytest.fixture()
def client(tmp_path, monkeypatch):
    db_path = tmp_path / "triage.db"
    url = f"sqlite:///{db_path.as_posix()}"
    monkeypatch.setenv("MC_ARTIFACTS_DIR", str(tmp_path / "artifacts"))
    monkeypatch.setenv("MC_APP_BUILDS_DIR", str(tmp_path / "app_builds"))
    monkeypatch.setenv("MC_ADMIN_USER", "admin")
    monkeypatch.setenv("MC_ADMIN_PASSWORD", "admin")
    monkeypatch.setenv("MC_SCHEDULE_ENABLED", "0")
    monkeypatch.setenv("MC_RUNTIME_CONFIG", str(tmp_path / "mc_runtime_config.json"))
    monkeypatch.setenv("MC_JOB_LOGS_DIR", str(tmp_path / "job_logs"))
    monkeypatch.setenv("MC_REPORTS_DIR", str(tmp_path / "reports"))
    monkeypatch.setenv("MC_API_TOKEN", "runner-triage-token")
    monkeypatch.setenv("MC_ADMIN_API_TOKEN", "admin-triage-token")
    monkeypatch.delenv("MC_ENV", raising=False)
    monkeypatch.delenv("AP_AI_API_KEY", raising=False)
    monkeypatch.delenv("MC_AI_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    reset_engine()
    from autopilot_platform.platform.ops.runtime_config import reload_runtime_config

    reload_runtime_config()
    app = create_app(database_url=url)
    with TestClient(app) as c:
        yield c
    reset_engine()
    reload_runtime_config()


def _login(client: TestClient, username: str = "admin", password: str = "admin") -> dict[str, str]:
    resp = client.post(
        "/api/v1/auth/login",
        json={"username": username, "password": password},
    )
    assert resp.status_code == 200, resp.text
    return {"Authorization": f"Bearer {resp.json()['access_token']}"}


def _add_user(client: TestClient, admin_headers: dict[str, str], username: str, password: str) -> None:
    resp = client.post(
        "/api/v1/auth/users",
        headers=admin_headers,
        json={"username": username, "password": password, "duty": "user"},
    )
    assert resp.status_code in (200, 201, 409), resp.text


def test_triage_job_failure_llm_and_graceful_fallback(client: TestClient) -> None:
    factory = session_factory()
    assert factory is not None
    db = factory()
    try:
        job = JobRow(
            id="job-llm-1",
            name="Login Regression",
            status="failed",
            project_id="p-triage",
            platform="web",
            error="NoSuchElementException: #login-btn not found",
            created_by="admin",
        )
        db.add(job)
        db.flush()
        db.add(
            CaseRunRow(
                job_id="job-llm-1",
                project_id="p-triage",
                case_name="test_login_flow",
                case_id="c-1",
                status="FAIL",
                fail_class="LocatorLookupError",
                error_message="timeout waiting for selector #login-btn",
            )
        )
        db.commit()
        append_job_log("job-llm-1", "[ERROR] LocatorLookupError: 元素未找到 #login-btn\n", replace=True)

        seen_messages: list[list[dict]] = []

        def fake_llm(messages: list[dict]) -> str:
            seen_messages.append(messages)
            return (
                "```json\n"
                + json.dumps(
                    {
                        "category": "locator_stale",
                        "confidence": 0.94,
                        "summary": "登录按钮定位符 #login-btn 失效导致用例失败。",
                        "root_cause": "前端改版将按钮 ID 调整为 data-testid=login-submit。",
                        "suggested_fix": "更新登录步骤选择器为 [data-testid='login-submit'] 并增加等待。",
                        "evidence": ["登录页 DOM 中不再存在 #login-btn"],
                    },
                    ensure_ascii=False,
                )
                + "\n```"
            )

        refined = triage_job_failure(db, "job-llm-1", use_llm=True, llm_fn=fake_llm)
        assert len(seen_messages) == 1
        assert refined["job_id"] == "job-llm-1"
        assert refined["used_llm"] is True
        assert refined["category"] == "locator_stale"
        assert refined["category_label"] == CATEGORY_LABELS["locator_stale"]
        assert refined["confidence"] == pytest.approx(0.94)
        assert "data-testid=login-submit" in refined["root_cause"]
        assert "[data-testid='login-submit']" in refined["suggested_fix"]
        assert len(refined["affected_steps"]) == 1
        assert "登录页 DOM 中不再存在 #login-btn" in refined["evidence"]

        def broken_llm(_messages: list[dict]) -> str:
            raise RuntimeError("upstream LLM timeout")

        fallback = triage_job_failure(db, "job-llm-1", use_llm=True, llm_fn=broken_llm)
        assert fallback["used_llm"] is False
        assert fallback["category"] == "locator_stale"
        assert fallback["category_label"] == CATEGORY_LABELS["locator_stale"]
        assert fallback["confidence"] >= 0.62
        assert fallback["suggested_fix"]
    finally:
        db.close()


def test_api_triage_job_failure_rbac_and_result_json(client: TestClient) -> None:
    admin_h = _login(client)
    _add_user(client, admin_h, "alice", "Alice123!")
    _add_user(client, admin_h, "bob", "Bob12345!")

    assert (
        client.post(
            "/api/v1/orgs",
            headers=admin_h,
            json={"id": "org-tri", "name": "Triage Org"},
        ).status_code
        == 200
    )
    assert (
        client.post(
            "/api/v1/projects",
            headers={**admin_h, "X-Org-Id": "org-tri"},
            json={"id": "p-tri", "name": "Triage Project", "org_id": "org-tri"},
        ).status_code
        == 200
    )
    assert (
        client.post(
            "/api/v1/projects/p-tri/members",
            headers=admin_h,
            json={"username": "alice", "role": "viewer"},
        ).status_code
        == 200
    )

    assert (
        client.post(
            "/api/v1/runners/register",
            headers=RUNNER_HEADERS,
            json={"runner_id": "r-tri", "hostname": "r-tri", "capabilities": ["web"]},
        ).status_code
        == 200
    )
    assert (
        client.post(
            "/api/v1/runners/heartbeat",
            headers=RUNNER_HEADERS,
            json={"runner_id": "r-tri", "inventory": [], "devices": []},
        ).status_code
        == 200
    )

    created = client.post(
        "/api/v1/jobs",
        headers=admin_h,
        json={
            "project_id": "p-tri",
            "name": "Checkout API",
            "project_dir": "/tmp/tri",
            "platform": "web",
            "preferred_runner_id": "r-tri",
        },
    )
    assert created.status_code == 200, created.text
    job_id = created.json()["id"]

    claimed = client.post("/api/v1/jobs/claim?runner_id=r-tri", headers=RUNNER_HEADERS)
    assert claimed.status_code == 200, claimed.text
    claimed_at = claimed.json()["claimed_at"]

    result_payload = {
        "suite": {"passed": 0, "failed": 1, "total": 1},
        "cases": [
            {
                "name": "checkout_order",
                "status": "FAIL",
                "steps": [
                    {
                        "name": "assert status",
                        "status": "FAIL",
                        "keyword_id": "http_assert_status",
                        "error": "AssertionError: status != 200",
                    }
                ],
            }
        ],
    }
    up = client.post(
        f"/api/v1/jobs/{job_id}/report",
        headers=RUNNER_HEADERS,
        params={"runner_id": "r-tri", "claimed_at": claimed_at},
        files={"file": ("result.json", json.dumps(result_payload).encode("utf-8"), "application/json")},
    )
    assert up.status_code == 200, up.text

    done = client.post(
        f"/api/v1/jobs/{job_id}/complete",
        headers=RUNNER_HEADERS,
        params={"runner_id": "r-tri", "claimed_at": claimed_at},
        json={"status": "failed", "error": "AssertionError: status != 200"},
    )
    assert done.status_code == 200, done.text

    # 1. 未认证用户 -> 401
    unauth = client.post(f"/api/v1/jobs/{job_id}/triage?use_llm=false")
    assert unauth.status_code == 401

    # 2. 非项目成员 -> 403
    bob_h = _login(client, "bob", "Bob12345!")
    forbidden = client.post(f"/api/v1/jobs/{job_id}/triage?use_llm=false", headers=bob_h)
    assert forbidden.status_code == 403

    # 3. 项目成员 (alice) -> 200
    alice_h = _login(client, "alice", "Alice123!")
    ok = client.post(f"/api/v1/jobs/{job_id}/triage?use_llm=false", headers=alice_h)
    assert ok.status_code == 200, ok.text
    body = ok.json()
    assert body["job_id"] == job_id
    assert body["category"] == "product_bug"
    assert body["category_label"] == CATEGORY_LABELS["product_bug"]
    assert body["used_llm"] is False
    assert any(s["keyword_id"] == "http_assert_status" for s in body["affected_steps"])

    # 4. 不存在的任务 -> 404
    missing = client.post("/api/v1/jobs/nonexistent-job/triage?use_llm=false", headers=alice_h)
    assert missing.status_code == 404


def test_triage_job_failure_redacts_secrets_before_llm(client: TestClient) -> None:
    factory = session_factory()
    assert factory is not None
    db = factory()
    try:
        job = JobRow(
            id="job-secret-1",
            name="Auth Secret Leak Guard",
            status="failed",
            project_id="p-sec",
            platform="web",
            error="HTTP 401 with Bearer eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.sig123 and password=MyPwd99",
            created_by="admin",
        )
        db.add(job)
        db.flush()
        db.add(
            CaseRunRow(
                job_id="job-secret-1",
                project_id="p-sec",
                case_name="test_auth_step",
                case_id="c-sec",
                status="FAIL",
                fail_class="AuthError",
                error_message="api_key=sk-secret1234567890 failed on https://admin:topsecret@api.local/v1",
            )
        )
        db.commit()
        append_job_log(
            "job-secret-1",
            (
                "Authorization: Basic dXNlcjpwYXNz\n"
                "Header: Bearer eyJhbGciOiJIUzI1NiJ9.eyJ1c2VyIjoiYSJ9.xyz999\n"
                "OpenAI: sk-secret1234567890 GitHub: ghp_1234567890abcdef AWS: AKIAIOSFODNN7EXAMPLE\n"
                "Connect https://admin:topsecret@api.local/v1?password=MyPwd99&token=tok_live_987654\n"
            ),
            replace=True,
        )

        captured_prompts: list[str] = []

        def inspect_llm(messages: list[dict]) -> str:
            captured_prompts.append(json.dumps(messages, ensure_ascii=False))
            return json.dumps(
                {
                    "category": "data_issue",
                    "confidence": 0.9,
                    "summary": "鉴权失败",
                    "root_cause": "令牌失效",
                    "suggested_fix": "刷新令牌",
                    "evidence": ["HTTP 401"],
                },
                ensure_ascii=False,
            )

        res = triage_job_failure(db, "job-secret-1", use_llm=True, llm_fn=inspect_llm)
        assert res["used_llm"] is True
        assert len(captured_prompts) == 1
        sent = captured_prompts[0]

        for leaked in (
            "eyJhbGciOiJIUzI1NiJ9",
            "sig123",
            "xyz999",
            "sk-secret1234567890",
            "MyPwd99",
            "topsecret",
            "dXNlcjpwYXNz",
            "ghp_1234567890abcdef",
            "AKIAIOSFODNN7EXAMPLE",
            "tok_live_987654",
        ):
            assert leaked not in sent, f"Secret leaked into LLM prompt: {leaked}"

        assert "Bearer ***" in sent
        assert "Authorization: Basic ***" in sent
        assert "password=***" in sent
        assert "https://admin:***@api.local/v1" in sent
    finally:
        db.close()


def test_triage_job_failure_sets_and_resets_ai_billing_scope(client: TestClient) -> None:
    factory = session_factory()
    assert factory is not None
    db = factory()
    try:
        db.add(ProjectRow(id="p-bill", name="Billing Project", org_id="org-bill"))
        db.add(
            JobRow(
                id="job-bill-1",
                name="Billing Scope Job",
                status="failed",
                project_id="p-bill",
                platform="web",
                error="AssertionError: expected 200",
                created_by="admin",
            )
        )
        db.commit()

        assert ai_usage.get_ai_billing_scope() == {"project_id": "", "org_id": ""}

        observed_scopes: list[dict[str, str]] = []

        def scope_llm(_messages: list[dict]) -> str:
            observed_scopes.append(ai_usage.get_ai_billing_scope())
            return json.dumps(
                {
                    "category": "product_bug",
                    "confidence": 0.85,
                    "summary": "断言失败",
                    "root_cause": "返回码异常",
                    "suggested_fix": "检查接口实现",
                    "evidence": ["AssertionError"],
                },
                ensure_ascii=False,
            )

        res = triage_job_failure(db, "job-bill-1", use_llm=True, llm_fn=scope_llm)
        assert res["used_llm"] is True
        assert observed_scopes == [{"project_id": "p-bill", "org_id": "org-bill"}]
        assert ai_usage.get_ai_billing_scope() == {"project_id": "", "org_id": ""}

        def failing_llm(_messages: list[dict]) -> str:
            observed_scopes.append(ai_usage.get_ai_billing_scope())
            raise RuntimeError("llm boom")

        fallback = triage_job_failure(db, "job-bill-1", use_llm=True, llm_fn=failing_llm)
        assert fallback["used_llm"] is False
        assert observed_scopes[-1] == {"project_id": "p-bill", "org_id": "org-bill"}
        assert ai_usage.get_ai_billing_scope() == {"project_id": "", "org_id": ""}
    finally:
        db.close()


def test_triage_intent_act_resolved_keyword_and_fail_fields(client: TestClient) -> None:
    admin_h = _login(client)
    assert (
        client.post(
            "/api/v1/orgs",
            headers=admin_h,
            json={"id": "org-intent", "name": "Intent Org"},
        ).status_code
        == 200
    )
    assert (
        client.post(
            "/api/v1/projects",
            headers={**admin_h, "X-Org-Id": "org-intent"},
            json={"id": "p-intent", "name": "Intent Project", "org_id": "org-intent"},
        ).status_code
        == 200
    )
    assert (
        client.post(
            "/api/v1/runners/register",
            headers=RUNNER_HEADERS,
            json={"runner_id": "r-intent", "hostname": "r-intent", "capabilities": ["web"]},
        ).status_code
        == 200
    )
    assert (
        client.post(
            "/api/v1/runners/heartbeat",
            headers=RUNNER_HEADERS,
            json={"runner_id": "r-intent", "inventory": [], "devices": []},
        ).status_code
        == 200
    )

    created = client.post(
        "/api/v1/jobs",
        headers=admin_h,
        json={
            "project_id": "p-intent",
            "name": "Intent Act Assert",
            "project_dir": "/tmp/intent",
            "platform": "web",
            "preferred_runner_id": "r-intent",
        },
    )
    assert created.status_code == 200, created.text
    job_id = created.json()["id"]

    claimed = client.post("/api/v1/jobs/claim?runner_id=r-intent", headers=RUNNER_HEADERS)
    assert claimed.status_code == 200, claimed.text
    claimed_at = claimed.json()["claimed_at"]

    result_payload = {
        "suite": {"passed": 0, "failed": 1, "total": 1},
        "cases": [
            {
                "name": "order_api_intent_case",
                "status": "FAIL",
                "steps": [
                    {
                        "name": "verify order response",
                        "status": "FAIL",
                        "keyword_id": "intent_act",
                        "resolved_keyword_id": "http_assert_status",
                        "fail_class": "AssertionError",
                        "fail_reason": "expected 200 got 500",
                    }
                ],
            }
        ],
    }
    up = client.post(
        f"/api/v1/jobs/{job_id}/report",
        headers=RUNNER_HEADERS,
        params={"runner_id": "r-intent", "claimed_at": claimed_at},
        files={"file": ("result.json", json.dumps(result_payload).encode("utf-8"), "application/json")},
    )
    assert up.status_code == 200, up.text

    done = client.post(
        f"/api/v1/jobs/{job_id}/complete",
        headers=RUNNER_HEADERS,
        params={"runner_id": "r-intent", "claimed_at": claimed_at},
        json={"status": "failed", "error": ""},
    )
    assert done.status_code == 200, done.text

    resp = client.post(f"/api/v1/jobs/{job_id}/triage?use_llm=false", headers=admin_h)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["category"] == "product_bug"
    assert body["category_label"] == CATEGORY_LABELS["product_bug"]
    assert any(
        s["keyword_id"] == "http_assert_status"
        and "AssertionError" in s["error"]
        and "expected 200 got 500" in s["error"]
        for s in body["affected_steps"]
    )
