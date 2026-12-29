"""Tests for Scoped CI/CD PATs, Reliable Outbox/Retry Webhooks, and GitHub/GitLab Status Adapters."""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from autopilot_platform.platform.app import create_app
from autopilot_platform.platform.core.db import session_factory
from autopilot_platform.platform.core.models import (
    ApiTokenRow,
    OrganizationMemberRow,
    OrganizationRow,
    ProjectMemberRow,
    ProjectRow,
    UserRow,
    WebhookDeliveryRow,
    WebhookSubscriptionRow,
    db_get,
    new_id,
    utcnow,
)
from autopilot_platform.platform.core.security import create_access_token, hash_password
from autopilot_platform.platform.ops.git_status import (
    build_git_status_request,
    post_git_commit_status,
)
from autopilot_platform.platform.ops.webhook_outbox import (
    compute_retry_backoff_seconds,
    decrypt_webhook_secret,
    encrypt_webhook_secret,
    enqueue_webhook_deliveries,
    process_pending_webhooks,
    sign_webhook_payload,
)


@pytest.fixture()
def app_client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("MC_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("MC_SCHEDULE_ENABLED", "0")
    monkeypatch.setenv("MC_CONFIG_SECRET", "test-pat-webhook-config-secret-32b!!")
    db_path = tmp_path / "test_pats_webhooks.db"
    app = create_app(database_url=f"sqlite:///{db_path}")
    client = TestClient(app)
    yield client, app


def _seed_users_and_projects() -> dict[str, Any]:
    factory = session_factory()
    assert factory is not None
    with factory() as db:
        admin = UserRow(
            username="pat_admin",
            password_hash=hash_password("Pass1234!"),
            role="admin",
        )
        alice = UserRow(
            username="pat_alice",
            password_hash=hash_password("Pass1234!"),
            role="operator",
        )
        bob = UserRow(
            username="pat_bob",
            password_hash=hash_password("Pass1234!"),
            role="operator",
        )
        db.add_all([admin, alice, bob])
        db.flush()

        org_a = OrganizationRow(id=new_id(), name="OrgA", created_by=admin.username)
        org_b = OrganizationRow(id=new_id(), name="OrgB", created_by=admin.username)
        db.add_all([org_a, org_b])
        db.flush()

        db.add_all(
            [
                OrganizationMemberRow(org_id=org_a.id, user_id=alice.id, role="member"),
                OrganizationMemberRow(org_id=org_b.id, user_id=bob.id, role="member"),
            ]
        )

        proj_a = ProjectRow(id=new_id(), name="ProjA", owner_user_id=alice.id, org_id=org_a.id)
        proj_b = ProjectRow(id=new_id(), name="ProjB", owner_user_id=bob.id, org_id=org_b.id)
        db.add_all([proj_a, proj_b])
        db.flush()

        db.add_all(
            [
                ProjectMemberRow(project_id=proj_a.id, user_id=alice.id, role="owner"),
                ProjectMemberRow(project_id=proj_b.id, user_id=bob.id, role="owner"),
            ]
        )
        db.commit()

        return {
            "admin_id": admin.id,
            "alice_id": alice.id,
            "bob_id": bob.id,
            "org_a_id": org_a.id,
            "org_b_id": org_b.id,
            "proj_a_id": proj_a.id,
            "proj_b_id": proj_b.id,
            "admin_jwt": create_access_token(
                sub=admin.id, username=admin.username, role="admin"
            ),
            "alice_jwt": create_access_token(
                sub=alice.id, username=alice.username, role="operator"
            ),
            "bob_jwt": create_access_token(
                sub=bob.id, username=bob.username, role="operator"
            ),
        }


# ---------------------------------------------------------------------------
# 1. Scoped CI/CD PAT Tests
# ---------------------------------------------------------------------------


def test_pat_lifecycle_auth_scopes_expiry_and_revocation(app_client) -> None:
    client, _ = app_client
    ctx = _seed_users_and_projects()

    # Alice cannot create a PAT scoped to Bob's project
    r_forbidden = client.post(
        "/api/v1/tokens",
        headers={"Authorization": f"Bearer {ctx['alice_jwt']}"},
        json={
            "name": "bad-proj-pat",
            "scopes": ["jobs:read"],
            "project_id": ctx["proj_b_id"],
        },
    )
    assert r_forbidden.status_code == 403

    # Invalid scope rejected
    r_bad_scope = client.post(
        "/api/v1/tokens",
        headers={"Authorization": f"Bearer {ctx['alice_jwt']}"},
        json={
            "name": "bad-scope-pat",
            "scopes": ["super:admin"],
            "project_id": ctx["proj_a_id"],
        },
    )
    assert r_bad_scope.status_code == 400

    # Alice creates a scoped PAT for ProjA with jobs:read
    r_create = client.post(
        "/api/v1/tokens",
        headers={"Authorization": f"Bearer {ctx['alice_jwt']}"},
        json={
            "name": "ci-reader",
            "scopes": ["jobs:read"],
            "project_id": ctx["proj_a_id"],
            "expires_in_days": 30,
        },
    )
    assert r_create.status_code == 201, r_create.text
    created = r_create.json()
    raw_pat = created["token"]
    token_id = created["id"]
    assert raw_pat.startswith("ap_pat_")
    assert created["token_prefix"] == raw_pat[:14]
    assert created["project_id"] == ctx["proj_a_id"]
    assert created["org_id"] == ctx["org_a_id"]
    assert created["scopes"] == ["jobs:read"]
    assert "token_hash" not in created

    # Listing PATs never exposes plaintext or hash
    r_list = client.get(
        "/api/v1/tokens",
        headers={"Authorization": f"Bearer {ctx['alice_jwt']}"},
    )
    assert r_list.status_code == 200
    items = r_list.json()["items"]
    assert len(items) == 1
    assert items[0]["id"] == token_id
    assert "token" not in items[0]
    assert "token_hash" not in items[0]

    # Authenticate with PAT: allowed on GET /api/v1/jobs for ProjA
    r_jobs_ok = client.get(
        f"/api/v1/jobs?project_id={ctx['proj_a_id']}",
        headers={"Authorization": f"Bearer {raw_pat}"},
    )
    assert r_jobs_ok.status_code == 200

    # Verify last_used_at was updated
    factory = session_factory()
    assert factory is not None
    with factory() as db:
        row = db_get(db, ApiTokenRow, token_id)
        assert row is not None
        assert row.last_used_at is not None

    # PAT scoped to ProjA is rejected when querying ProjB
    r_wrong_proj = client.get(
        f"/api/v1/jobs?project_id={ctx['proj_b_id']}",
        headers={"Authorization": f"Bearer {raw_pat}"},
    )
    assert r_wrong_proj.status_code == 403

    # PAT scoped to OrgA is rejected when sending X-Org-Id for OrgB
    r_wrong_org = client.get(
        f"/api/v1/jobs?project_id={ctx['proj_a_id']}",
        headers={
            "Authorization": f"Bearer {raw_pat}",
            "X-Org-Id": ctx["org_b_id"],
        },
    )
    assert r_wrong_org.status_code == 403

    # PAT with only jobs:read is rejected on write endpoint POST /api/v1/jobs
    r_write_denied = client.post(
        "/api/v1/jobs",
        headers={"Authorization": f"Bearer {raw_pat}"},
        json={"project_id": ctx["proj_a_id"]},
    )
    assert r_write_denied.status_code == 403

    # Bob cannot revoke Alice's PAT
    r_bob_del = client.delete(
        f"/api/v1/tokens/{token_id}",
        headers={"Authorization": f"Bearer {ctx['bob_jwt']}"},
    )
    assert r_bob_del.status_code == 403

    # Expiry check: set expires_at in the past -> 401
    with factory() as db:
        row = db_get(db, ApiTokenRow, token_id)
        assert row is not None
        row.expires_at = utcnow() - timedelta(minutes=1)
        db.commit()
    r_expired = client.get(
        f"/api/v1/jobs?project_id={ctx['proj_a_id']}",
        headers={"Authorization": f"Bearer {raw_pat}"},
    )
    assert r_expired.status_code == 401

    # Restore expiry, then revoke via DELETE and verify 401
    with factory() as db:
        row = db_get(db, ApiTokenRow, token_id)
        assert row is not None
        row.expires_at = utcnow() + timedelta(days=5)
        db.commit()

    r_revoke = client.delete(
        f"/api/v1/tokens/{token_id}",
        headers={"Authorization": f"Bearer {ctx['alice_jwt']}"},
    )
    assert r_revoke.status_code == 200
    assert r_revoke.json()["ok"] is True

    r_revoked = client.get(
        f"/api/v1/jobs?project_id={ctx['proj_a_id']}",
        headers={"Authorization": f"Bearer {raw_pat}"},
    )
    assert r_revoked.status_code == 401


def test_org_only_admin_pat_cannot_cross_org_or_hit_global_admin(app_client) -> None:
    client, _ = app_client
    ctx = _seed_users_and_projects()

    # Admin creates an org-only PAT bound to OrgA with wildcard scope
    r_org_pat = client.post(
        "/api/v1/tokens",
        headers={"Authorization": f"Bearer {ctx['admin_jwt']}"},
        json={
            "name": "admin-org-a-pat",
            "scopes": ["*"],
            "org_id": ctx["org_a_id"],
        },
    )
    assert r_org_pat.status_code == 201, r_org_pat.text
    org_pat = r_org_pat.json()["token"]

    # Allowed on ProjA (in OrgA)
    r_ok = client.get(
        f"/api/v1/jobs?project_id={ctx['proj_a_id']}",
        headers={"Authorization": f"Bearer {org_pat}"},
    )
    assert r_ok.status_code == 200, r_ok.text

    # Denied on ProjB (in OrgB) even though PAT belongs to platform admin
    r_cross_org = client.get(
        f"/api/v1/jobs?project_id={ctx['proj_b_id']}",
        headers={"Authorization": f"Bearer {org_pat}"},
    )
    assert r_cross_org.status_code == 403, r_cross_org.text

    # Denied on global admin endpoints (/jobs/reclaim, /reports/purge)
    r_reclaim = client.post(
        "/api/v1/jobs/reclaim",
        headers={"Authorization": f"Bearer {org_pat}"},
    )
    assert r_reclaim.status_code == 403, r_reclaim.text

    # Admin PAT with narrow scope (no org/project restriction, but not "*") is also rejected
    r_narrow_pat = client.post(
        "/api/v1/tokens",
        headers={"Authorization": f"Bearer {ctx['admin_jwt']}"},
        json={
            "name": "admin-narrow-pat",
            "scopes": ["jobs:write"],
        },
    )
    assert r_narrow_pat.status_code == 201, r_narrow_pat.text
    narrow_pat = r_narrow_pat.json()["token"]
    r_reclaim_narrow = client.post(
        "/api/v1/jobs/reclaim",
        headers={"Authorization": f"Bearer {narrow_pat}"},
    )
    assert r_reclaim_narrow.status_code == 403, r_reclaim_narrow.text


# ---------------------------------------------------------------------------
# 2. Webhook Subscription CRUD & Outbox Retry / Dead-Letter Tests
# ---------------------------------------------------------------------------


def test_webhook_subscription_crud_and_secret_protection(app_client) -> None:
    client, _ = app_client
    ctx = _seed_users_and_projects()

    # SSRF private IP rejected
    r_ssrf = client.post(
        "/api/v1/webhooks/subscriptions",
        headers={"Authorization": f"Bearer {ctx['alice_jwt']}"},
        json={
            "name": "bad-ssrf",
            "project_id": ctx["proj_a_id"],
            "url": "http://169.254.169.254/latest/meta-data",
            "events": ["job.completed"],
        },
    )
    assert r_ssrf.status_code == 400

    # Create project subscription with secret
    r_create = client.post(
        "/api/v1/webhooks/subscriptions",
        headers={"Authorization": f"Bearer {ctx['alice_jwt']}"},
        json={
            "name": "ci-hook",
            "project_id": ctx["proj_a_id"],
            "url": "https://hooks.example.com/autopilot",
            "secret": "super-secret-signing-key",
            "events": ["job.completed", "job.failed"],
        },
    )
    assert r_create.status_code == 201, r_create.text
    sub = r_create.json()
    sub_id = sub["id"]
    assert sub["has_secret"] is True
    assert "secret" not in sub
    assert "secret_enc" not in sub
    assert sub["project_id"] == ctx["proj_a_id"]

    # Secret is encrypted at rest in DB
    factory = session_factory()
    assert factory is not None
    with factory() as db:
        row = db_get(db, WebhookSubscriptionRow, sub_id)
        assert row is not None
        assert row.secret_enc != "super-secret-signing-key"
        assert row.secret_enc.startswith(("enc:v1:", "enc:wh1:"))
        assert decrypt_webhook_secret(row.secret_enc) == "super-secret-signing-key"

    # Bob cannot list Alice's project subscriptions
    r_bob_list = client.get(
        f"/api/v1/webhooks/subscriptions?project_id={ctx['proj_a_id']}",
        headers={"Authorization": f"Bearer {ctx['bob_jwt']}"},
    )
    assert r_bob_list.status_code == 403

    # Alice lists subscriptions
    r_list = client.get(
        f"/api/v1/webhooks/subscriptions?project_id={ctx['proj_a_id']}",
        headers={"Authorization": f"Bearer {ctx['alice_jwt']}"},
    )
    assert r_list.status_code == 200
    assert r_list.json()["total"] == 1
    assert "secret" not in r_list.json()["items"][0]

    # Delete subscription
    r_del = client.delete(
        f"/api/v1/webhooks/subscriptions/{sub_id}",
        headers={"Authorization": f"Bearer {ctx['alice_jwt']}"},
    )
    assert r_del.status_code == 200
    assert r_del.json()["ok"] is True


def test_webhook_outbox_delivery_backoff_and_dead_letter(
    app_client, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, _ = app_client
    ctx = _seed_users_and_projects()

    # Verify backoff formula: 30s * 2^(attempt-1), capped at 3600s
    assert compute_retry_backoff_seconds(1) == 30
    assert compute_retry_backoff_seconds(2) == 60
    assert compute_retry_backoff_seconds(3) == 120
    assert compute_retry_backoff_seconds(4) == 240
    assert compute_retry_backoff_seconds(10) == 3600

    factory = session_factory()
    assert factory is not None
    with factory() as db:
        sub = WebhookSubscriptionRow(
            name="proj-a-hook",
            org_id=ctx["org_a_id"],
            project_id=ctx["proj_a_id"],
            url="https://hooks.example.com/proj-a",
            secret_enc=encrypt_webhook_secret("hook-secret-1"),
            events_json='["job.completed"]',
            enabled=True,
            created_by="pat_alice",
        )
        db.add(sub)
        db.commit()
        sub_id = sub.id

        # Enqueue matching event + extra_url
        rows = enqueue_webhook_deliveries(
            db,
            event="job.completed",
            payload={"event": "job.completed", "job": {"id": "job-1"}},
            job_id="job-1",
            project_id=ctx["proj_a_id"],
            org_id=ctx["org_a_id"],
            extra_url="https://extra.example.com/cb",
            extra_secret="extra-sec",
            max_attempts=3,
        )
        assert len(rows) == 2
        sub_delivery_id = rows[0].id
        extra_delivery_id = rows[1].id

    # First delivery pass: proj-a-hook succeeds (200), extra fails (500)
    calls: list[dict[str, Any]] = []

    def fake_deliver(url: str, body: bytes, *, event: str, secret: str = "", timeout_sec: float = 10.0):
        calls.append({"url": url, "body": body, "event": event, "secret": secret})
        if "proj-a" in url:
            return True, 200, ""
        return False, 500, "HTTP 500: upstream error"

    monkeypatch.setattr(
        "autopilot_platform.platform.ops.webhook_outbox.deliver_webhook_http",
        fake_deliver,
    )

    t0 = utcnow()
    with factory() as db:
        stats1 = process_pending_webhooks(db, limit=10, now=t0)
        assert stats1 == {"processed": 2, "delivered": 1, "retried": 1, "dead": 0}

        d_ok = db_get(db, WebhookDeliveryRow, sub_delivery_id)
        d_fail = db_get(db, WebhookDeliveryRow, extra_delivery_id)
        assert d_ok is not None and d_ok.status == "delivered"
        assert d_ok.delivered_at is not None
        assert d_ok.last_status_code == 200

        assert d_fail is not None and d_fail.status == "pending"
        assert d_fail.attempt_count == 1
        assert d_fail.last_status_code == 500
        assert d_fail.next_retry_at is not None

        # Verify HMAC signature helper matches expected format
        sig = sign_webhook_payload(calls[0]["body"], calls[0]["secret"])
        assert sig.startswith("sha256=")
        assert calls[0]["event"] == "job.completed"

        # Calling again immediately (t0 + 10s < 30s backoff) should process nothing
        stats_early = process_pending_webhooks(db, limit=10, now=t0 + timedelta(seconds=10))
        assert stats_early["processed"] == 0

        # Attempt 2 at t0 + 35s -> fails again, backoff 60s
        t1 = t0 + timedelta(seconds=35)
        stats2 = process_pending_webhooks(db, limit=10, now=t1)
        assert stats2 == {"processed": 1, "delivered": 0, "retried": 1, "dead": 0}

        # Attempt 3 at t1 + 65s -> reaches max_attempts=3 -> dead
        t2 = t1 + timedelta(seconds=65)
        stats3 = process_pending_webhooks(db, limit=10, now=t2)
        assert stats3 == {"processed": 1, "delivered": 0, "retried": 0, "dead": 1}

        d_dead = db_get(db, WebhookDeliveryRow, extra_delivery_id)
        assert d_dead is not None
        assert d_dead.status == "dead"
        assert d_dead.attempt_count == 3
        assert d_dead.next_retry_at is None

    # Inspect deliveries via API as Alice
    r_deliv = client.get(
        f"/api/v1/webhooks/deliveries?subscription_id={sub_id}",
        headers={"Authorization": f"Bearer {ctx['alice_jwt']}"},
    )
    assert r_deliv.status_code == 200
    body = r_deliv.json()
    assert body["total"] == 1
    assert body["items"][0]["status"] == "delivered"
    assert "secret" not in body["items"][0]
    assert "secret_enc" not in body["items"][0]


# ---------------------------------------------------------------------------
# 3. GitHub & GitLab Commit Status Adapter Tests
# ---------------------------------------------------------------------------


def test_git_status_request_builders_and_ssrf_guard() -> None:
    gh = build_git_status_request(
        "github",
        repo="acme/mobile-app",
        sha="a1b2c3d4e5f6",
        state="passed",
        target_url="https://ci.example.com/jobs/123",
        description="All 42 tests passed",
        context="autopilot/e2e",
        token="ghp_test_token",
    )
    assert gh["provider"] == "github"
    assert gh["url"] == "https://api.github.com/repos/acme/mobile-app/statuses/a1b2c3d4e5f6"
    assert gh["headers"]["Authorization"] == "Bearer ghp_test_token"
    assert gh["payload"] == {
        "state": "success",
        "target_url": "https://ci.example.com/jobs/123",
        "description": "All 42 tests passed",
        "context": "autopilot/e2e",
    }

    gl = build_git_status_request(
        "gitlab",
        repo="group/sub/mobile-app",
        sha="deadbeef0011",
        state="failure",
        target_url="https://ci.example.com/jobs/456",
        description="2 tests failed",
        token="glpat_test_token",
    )
    assert gl["provider"] == "gitlab"
    assert (
        gl["url"]
        == "https://gitlab.com/api/v4/projects/group%2Fsub%2Fmobile-app/statuses/deadbeef0011"
    )
    assert gl["headers"]["PRIVATE-TOKEN"] == "glpat_test_token"
    assert gl["payload"] == {
        "state": "failed",
        "target_url": "https://ci.example.com/jobs/456",
        "description": "2 tests failed",
        "name": "autopilot/tests",
    }

    # Unsupported provider rejected
    with pytest.raises(ValueError):
        build_git_status_request("bitbucket", repo="a/b", sha="abcd1234", state="success")

    # SSRF private/loopback api_base_url rejected
    with pytest.raises(ValueError):
        build_git_status_request(
            "github",
            repo="acme/app",
            sha="abcd1234",
            state="success",
            api_base_url="http://127.0.0.1:8080",
        )


def test_post_git_commit_status_mocked_http(monkeypatch: pytest.MonkeyPatch) -> None:
    from autopilot_platform.core.webhook_security import PinnedWebhookTarget

    monkeypatch.setattr(
        "autopilot_platform.platform.ops.git_status.pin_webhook_url",
        lambda url: PinnedWebhookTarget(url=url, host_header="api.github.com"),
    )

    class _FakeResp:
        status_code = 201
        headers: dict[str, str] = {}
        text = '{"id": 1}'

    class _FakeClient:
        def __init__(self, *args, **kwargs):
            self.kwargs = kwargs

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def post(self, url, *, content, headers, extensions=None):
            assert "/repos/acme/app/statuses/1234abcd" in url
            assert headers["Authorization"] == "Bearer tok123"
            return _FakeResp()

    import httpx

    monkeypatch.setattr(httpx, "Client", _FakeClient)

    ok, code, err = post_git_commit_status(
        "github",
        repo="acme/app",
        sha="1234abcd",
        state="success",
        description="Green",
        token="tok123",
    )
    assert ok is True
    assert code == 201
    assert err == ""


def test_webhook_org_isolation_no_duplicate_post_and_no_starvation(
    app_client, monkeypatch: pytest.MonkeyPatch
) -> None:
    from autopilot_platform.platform.ops import notify as notify_mod

    client, _ = app_client
    ctx = _seed_users_and_projects()

    factory = session_factory()
    assert factory is not None
    with factory() as db:
        # Create a second project in OrgA owned by admin (Alice has NO access to it)
        hidden_proj = ProjectRow(
            id=new_id(), name="HiddenProjA", owner_user_id=ctx["admin_id"], org_id=ctx["org_a_id"]
        )
        db.add(hidden_proj)
        db.flush()
        db.add(
            ProjectMemberRow(
                project_id=hidden_proj.id, user_id=ctx["admin_id"], role="owner"
            )
        )
        sub_org = WebhookSubscriptionRow(
            name="org-a-hook",
            org_id=ctx["org_a_id"],
            project_id="",
            url="https://hooks.example.com/org-a",
            events_json='["job.failed"]',
            enabled=True,
            created_by="pat_admin",
        )
        sub_visible = WebhookSubscriptionRow(
            name="visible-proj-hook",
            org_id=ctx["org_a_id"],
            project_id=ctx["proj_a_id"],
            url="https://hooks.example.com/proj-a-vis",
            events_json='["*"]',
            enabled=True,
            created_by="pat_alice",
        )
        sub_hidden = WebhookSubscriptionRow(
            name="hidden-proj-hook",
            org_id=ctx["org_a_id"],
            project_id=hidden_proj.id,
            url="https://hooks.example.com/proj-a-hidden",
            events_json='["*"]',
            enabled=True,
            created_by="pat_admin",
        )
        db.add_all([sub_org, sub_visible, sub_hidden])
        db.commit()
        hidden_sub_id = sub_hidden.id
        org_sub_id = sub_org.id
        visible_sub_id = sub_visible.id

    # Listing by org_id must hide hidden_proj's subscription from Alice
    r_org = client.get(
        f"/api/v1/webhooks/subscriptions?org_id={ctx['org_a_id']}",
        headers={"Authorization": f"Bearer {ctx['alice_jwt']}"},
    )
    assert r_org.status_code == 200, r_org.text
    returned_ids = {item["id"] for item in r_org.json()["items"]}
    assert org_sub_id in returned_ids
    assert visible_sub_id in returned_ids
    assert hidden_sub_id not in returned_ids

    # notify_job_event resolves org_id from ProjectRow AND does not duplicate direct _post_async
    direct_posts: list[str] = []
    monkeypatch.setattr(
        notify_mod,
        "_post_async",
        lambda url, *a, **kw: direct_posts.append(url),
    )
    notify_mod.notify_job_event(
        "job.failed",
        {"id": "job-org-resolve-1", "project_id": ctx["proj_a_id"]},
        override_url="https://extra.example.com/no-dup",
    )
    assert direct_posts == []

    with factory() as db:
        from sqlalchemy import select

        deliveries = list(
            db.scalars(
                select(WebhookDeliveryRow).where(
                    WebhookDeliveryRow.job_id == "job-org-resolve-1"
                )
            ).all()
        )
        urls = {d.url for d in deliveries}
        assert "https://hooks.example.com/org-a" in urls
        assert "https://hooks.example.com/proj-a-vis" in urls
        assert "https://extra.example.com/no-dup" in urls

    # Outbox SQL filtering prevents starvation by many future-scheduled rows
    t_now = utcnow()
    with factory() as db:
        # Mark earlier test deliveries as delivered so only our starvation fixture rows are pending
        from sqlalchemy import update

        db.execute(
            update(WebhookDeliveryRow)
            .where(WebhookDeliveryRow.status == "pending")
            .values(status="delivered")
        )
        # Insert 10 older rows scheduled in the future
        for idx in range(10):
            db.add(
                WebhookDeliveryRow(
                    subscription_id="",
                    job_id=f"future-{idx}",
                    event="job.failed",
                    url=f"https://future.example.com/{idx}",
                    payload_json="{}",
                    status="pending",
                    attempt_count=1,
                    max_attempts=5,
                    next_retry_at=t_now + timedelta(hours=1),
                    created_at=t_now - timedelta(minutes=10 - idx),
                )
            )
        # Insert 1 newer due row
        due_row = WebhookDeliveryRow(
            subscription_id="",
            job_id="due-now-1",
            event="job.failed",
            url="https://due.example.com/now",
            payload_json="{}",
            status="pending",
            attempt_count=0,
            max_attempts=5,
            next_retry_at=t_now - timedelta(seconds=1),
            created_at=t_now,
        )
        db.add(due_row)
        db.commit()
        due_id = due_row.id

    delivered_urls: list[str] = []
    monkeypatch.setattr(
        "autopilot_platform.platform.ops.webhook_outbox.deliver_webhook_http",
        lambda url, body, *, event, secret="", timeout_sec=10.0: (
            delivered_urls.append(url) or True,
            200,
            "",
        ),
    )
    with factory() as db:
        stats = process_pending_webhooks(db, limit=1, now=t_now)
        assert stats["delivered"] == 1
        refreshed = db_get(db, WebhookDeliveryRow, due_id)
        assert refreshed is not None
        assert refreshed.status == "delivered"
        assert delivered_urls == ["https://due.example.com/now"]
