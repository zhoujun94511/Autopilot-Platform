"""Audit wave platform backend regression tests (T1.2, T3.1-T3.4, T4.3-T4.4, T6.1)."""

from __future__ import annotations

import base64
import io
import json
import zipfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import inspect, select

from autopilot_platform.platform.app import create_app
from autopilot_platform.platform.core.db import reset_engine, session_factory
from autopilot_platform.platform.core.models import (
    AuditLogRow,
    DeviceRow,
    JobRow,
    LoginRateRow,
    RunnerRow,
    ScheduleRow,
    UserRow,
)


@pytest.fixture()
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    db_path = tmp_path / "audit_wave.db"
    url = f"sqlite:///{db_path.as_posix()}"
    monkeypatch.setenv("MC_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("MC_ARTIFACTS_DIR", str(tmp_path / "artifacts"))
    monkeypatch.setenv("MC_APP_BUILDS_DIR", str(tmp_path / "app_builds"))
    monkeypatch.setenv("MC_JOB_LOGS_DIR", str(tmp_path / "job_logs"))
    monkeypatch.setenv("MC_RUNTIME_CONFIG", str(tmp_path / "mc_runtime_config.json"))
    monkeypatch.setenv("MC_CONFIG_SECRET", "strong-config-secret-for-audit-tests-32b!")
    monkeypatch.setenv("MC_ADMIN_USER", "admin")
    monkeypatch.setenv("MC_ADMIN_PASSWORD", "admin")
    monkeypatch.setenv("MC_API_TOKEN", "runner-exec-token-123456")
    monkeypatch.setenv("MC_ADMIN_API_TOKEN", "ops-admin-token-654321")
    monkeypatch.setenv("MC_SCHEDULE_ENABLED", "0")
    monkeypatch.delenv("MC_ENV", raising=False)
    monkeypatch.delenv("MC_BEHIND_HTTPS_PROXY", raising=False)
    reset_engine()
    from autopilot_platform.platform.core import login_rate
    from autopilot_platform.platform.identity import ide_handoff
    from autopilot_platform.platform.ops.runtime_config import reload_runtime_config

    login_rate.reset_for_tests()
    ide_handoff.reset_for_tests()
    reload_runtime_config()
    app = create_app(database_url=url)
    with TestClient(app) as c:
        yield c
    ide_handoff.reset_for_tests()
    login_rate.reset_for_tests()
    reset_engine()
    reload_runtime_config()


def _login(client: TestClient, username: str, password: str) -> dict[str, str]:
    r = client.post("/api/v1/auth/login", json={"username": username, "password": password})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


def _setup_two_orgs(client: TestClient) -> dict[str, dict[str, str]]:
    ah = _login(client, "admin", "admin")
    for oid in ("org-a", "org-b"):
        assert client.post("/api/v1/orgs", headers=ah, json={"id": oid, "name": oid}).status_code == 200
        assert (
            client.post(
                "/api/v1/projects",
                headers={**ah, "X-Org-Id": oid},
                json={"id": f"proj-{oid[-1]}", "name": f"Proj {oid[-1]}", "org_id": oid},
            ).status_code
            == 200
        )

    for uname, pwd in (
        ("admin_a", "AdminA123"),
        ("viewer_a", "ViewerA123"),
        ("owner_a", "OwnerA123"),
        ("user_b", "UserB123"),
    ):
        assert (
            client.post(
                "/api/v1/auth/users",
                headers=ah,
                json={"username": uname, "password": pwd, "duty": "user"},
            ).status_code
            == 200
        )

    assert client.post("/api/v1/orgs/org-a/members", headers=ah, json={"username": "admin_a", "role": "admin"}).status_code == 200
    assert client.post("/api/v1/orgs/org-a/members", headers=ah, json={"username": "viewer_a", "role": "member"}).status_code == 200
    assert client.post("/api/v1/orgs/org-a/members", headers=ah, json={"username": "owner_a", "role": "member"}).status_code == 200
    assert client.post("/api/v1/orgs/org-b/members", headers=ah, json={"username": "user_b", "role": "admin"}).status_code == 200

    assert client.post("/api/v1/projects/proj-a/members", headers=ah, json={"username": "viewer_a", "role": "viewer"}).status_code == 200
    assert client.post("/api/v1/projects/proj-a/members", headers=ah, json={"username": "owner_a", "role": "owner"}).status_code == 200
    assert client.post("/api/v1/projects/proj-b/members", headers=ah, json={"username": "user_b", "role": "owner"}).status_code == 200

    return {
        "platform_admin": ah,
        "admin_a": {**_login(client, "admin_a", "AdminA123"), "X-Org-Id": "org-a"},
        "viewer_a": {**_login(client, "viewer_a", "ViewerA123"), "X-Org-Id": "org-a"},
        "owner_a": {**_login(client, "owner_a", "OwnerA123"), "X-Org-Id": "org-a"},
        "user_b": {**_login(client, "user_b", "UserB123"), "X-Org-Id": "org-b"},
    }


def test_runner_provision_blocks_unscoped_or_ide_or_managed_hijack(client: TestClient):
    ctx = _setup_two_orgs(client)
    ah, admin_a, owner_a = ctx["platform_admin"], ctx["admin_a"], ctx["owner_a"]

    factory = session_factory()
    assert factory is not None
    with factory() as db:
        db.add(RunnerRow(runner_id="global-unscoped", org_id="", registration_source="platform"))
        db.add(RunnerRow(runner_id="managed-local", org_id="org-a", registration_source="managed"))
        db.commit()

    # Private IDE runner registered by owner_a
    r = client.post(
        "/api/v1/runners/register",
        headers=owner_a,
        json={"runner_id": "ide-priv-a", "hostname": "dev-laptop", "registration_source": "ide"},
    )
    assert r.status_code == 200

    # Org admin cannot hijack unscoped "", managed (reserved 400), or private IDE runners
    for target_rid, expected_codes in (
        ("global-unscoped", (409,)),
        ("managed-local", (400, 409)),
        ("ide-priv-a", (409,)),
    ):
        res = client.post(
            "/api/v1/runners/provision",
            headers=admin_a,
            json={"runner_id": target_rid, "org_id": "org-a", "project_ids": ["proj-a"]},
        )
        assert res.status_code in expected_codes, f"{target_rid} should be in {expected_codes}: {res.text}"

    # Org admin cannot bind cross-org project
    cross = client.post(
        "/api/v1/runners/provision",
        headers=admin_a,
        json={"runner_id": "org-a-runner", "org_id": "org-a", "project_ids": ["proj-b"]},
    )
    assert cross.status_code == 400

    # Legitimate org-a runner provision succeeds
    ok = client.post(
        "/api/v1/runners/provision",
        headers=admin_a,
        json={"runner_id": "org-a-runner", "org_id": "org-a", "project_ids": ["proj-a"]},
    )
    assert ok.status_code == 200, ok.text
    _ = ah


def test_schedule_update_prevents_confused_deputy_and_viewer_retarget(client: TestClient):
    ctx = _setup_two_orgs(client)
    ah, owner_a, viewer_a = ctx["platform_admin"], ctx["owner_a"], ctx["viewer_a"]

    # Admin creates a schedule in proj-a
    created = client.post(
        "/api/v1/schedules",
        headers={**ah, "X-Org-Id": "org-a"},
        json={
            "name": "nightly",
            "project_id": "proj-a",
            "project_dir": "/tmp/proj-a",
            "platform": "web",
            "enabled": False,
        },
    )
    assert created.status_code == 200, created.text
    sid = created.json()["id"]

    # Create a second project where owner_a is ONLY viewer
    assert (
        client.post(
            "/api/v1/projects",
            headers={**ah, "X-Org-Id": "org-a"},
            json={"id": "proj-a-ro", "name": "Readonly", "org_id": "org-a"},
        ).status_code
        == 200
    )
    assert (
        client.post(
            "/api/v1/projects/proj-a-ro/members",
            headers=ah,
            json={"username": "owner_a", "role": "viewer"},
        ).status_code
        == 200
    )

    # viewer_a cannot update schedule at all
    assert (
        client.patch(f"/api/v1/schedules/{sid}", headers=viewer_a, json={"name": "hijack"}).status_code
        == 403
    )

    # owner_a has write on proj-a, but only viewer on proj-a-ro -> retargeting project_id must 403
    retarget = client.patch(
        f"/api/v1/schedules/{sid}",
        headers=owner_a,
        json={"project_id": "proj-a-ro"},
    )
    assert retarget.status_code == 403, retarget.text

    # Clearing both project_dir and artifact_id returns 400 (not 500)
    empty_src = client.patch(
        f"/api/v1/schedules/{sid}",
        headers=owner_a,
        json={"project_dir": "", "artifact_id": None},
    )
    assert empty_src.status_code == 400

    # Changing execution target rebinds creator_user_id / created_by to owner_a
    edited = client.patch(
        f"/api/v1/schedules/{sid}",
        headers=owner_a,
        json={"entry_paths": ["cases/smoke.tc.yaml"]},
    )
    assert edited.status_code == 200, edited.text
    assert edited.json()["created_by"] == "owner_a"
    factory = session_factory()
    assert factory is not None
    with factory() as db:
        srow = db.get(ScheduleRow, sid)
        urow = db.scalar(select(UserRow).where(UserRow.username == "owner_a"))
        assert srow is not None and urow is not None
        assert srow.creator_user_id == urow.id


def test_proxy_metrics_cookie_managed_runner_and_login_rate_hardening(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
):
    from autopilot_platform.platform.core import login_rate
    from autopilot_platform.platform.core.settings import allow_managed_runner, validate_bind_security

    # Managed runner denied in production even on loopback, and denied behind https proxy
    monkeypatch.setenv("MC_ALLOW_MANAGED_RUNNER", "1")
    monkeypatch.setenv("MC_HOST", "127.0.0.1")
    monkeypatch.setenv("MC_ENV", "production")
    assert allow_managed_runner() is False
    monkeypatch.delenv("MC_ENV", raising=False)
    monkeypatch.setenv("MC_BEHIND_HTTPS_PROXY", "1")
    assert allow_managed_runner() is False
    with pytest.raises(RuntimeError):
        validate_bind_security("127.0.0.1")

    # /metrics behind proxy or with X-Forwarded-For requires auth
    assert client.get("/metrics").status_code == 401
    monkeypatch.delenv("MC_BEHIND_HTTPS_PROXY", raising=False)
    assert client.get("/metrics", headers={"X-Forwarded-For": "203.0.113.10"}).status_code == 401
    assert client.get("/metrics", headers={"X-API-Token": "ops-admin-token-654321"}).status_code == 200

    # _cookie_secure ignores spoofed X-Forwarded-Proto when not behind_https_proxy
    login_res = client.post(
        "/api/v1/auth/login",
        headers={"X-Forwarded-Proto": "https"},
        json={"username": "admin", "password": "admin"},
    )
    assert login_res.status_code == 200
    set_cookie_hdr = login_res.headers.get("set-cookie", "")
    assert "Secure" not in set_cookie_hdr

    # Secondary per-username rate limit blocks rotating IPs after 20 failures
    login_rate.reset_for_tests()
    factory = session_factory()
    assert factory is not None
    with factory() as db:
        for i in range(login_rate.MAX_USER_FAILURES):
            ip_key = f"198.51.100.{i}|admin"
            login_rate.assert_login_allowed(ip_key, db)
            login_rate.note_login_failure(ip_key, db)
        with pytest.raises(PermissionError):
            login_rate.assert_login_allowed("203.0.113.99|admin", db)
        assert db.get(LoginRateRow, "user|admin") is not None


def test_stream_and_remote_token_check_live_user_and_ide_handoff_uses_db(client: TestClient):
    from autopilot_platform.platform.auth import auth_from_device_remote_token, require_stream_auth
    from autopilot_platform.platform.core.security import (
        create_device_remote_token,
        create_stream_token,
    )
    from fastapi import HTTPException

    ah = _login(client, "admin", "admin")
    u = client.post(
        "/api/v1/auth/users",
        headers=ah,
        json={"username": "stream_op", "password": "StreamOp12", "duty": "user"},
    ).json()
    uid = u["id"]

    st_tok = create_stream_token(sub=uid, role="admin", username="stream_op", job_id="job-1")
    rm_tok = create_device_remote_token(
        sub=uid,
        role="admin",
        username="stream_op",
        session_id="sess-1",
        device_id="dev-1",
        runner_id="run-1",
    )
    # Live role in DB is "operator", not forged/stale "admin" in token payload
    assert require_stream_auth(st_tok).role == "operator"
    assert auth_from_device_remote_token(rm_tok, "sess-1").role == "operator"

    # Disabling user revokes both stream token and remote WS token immediately
    assert client.patch(f"/api/v1/auth/users/{uid}", headers=ah, json={"disabled": True}).status_code == 200
    with pytest.raises(HTTPException) as exc1:
        require_stream_auth(st_tok)
    assert exc1.value.status_code == 401
    with pytest.raises(HTTPException) as exc2:
        auth_from_device_remote_token(rm_tok, "sess-1")
    assert exc2.value.status_code == 401

    # IDE handoff persists in DB ops_locks and is single-use
    handoff = client.post("/api/v1/auth/ide-handoff", headers=ah)
    assert handoff.status_code == 200
    code = handoff.json()["code"]
    redeemed = client.post("/api/v1/auth/ide-handoff/consume", json={"code": code})
    assert redeemed.status_code == 200
    replay = client.post("/api/v1/auth/ide-handoff/consume", json={"code": code})
    assert replay.status_code == 401


def test_saml_escaping_conditions_replay_and_oidc_state_replay_and_cookie(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
):
    from datetime import datetime, timedelta, timezone
    from autopilot_platform.platform.identity import oidc as oidc_mod, saml as saml_mod

    # SAML XML attribute escaping + replay + conditions + refresh cookie
    monkeypatch.setenv("MC_SAML_ENABLED", "1")
    monkeypatch.setenv("MC_SAML_IDP_SSO_URL", "https://idp.example/sso")
    monkeypatch.setenv("MC_SAML_IDP_ENTITY_ID", "https://idp.example")
    monkeypatch.setenv("MC_SAML_SP_ENTITY_ID", 'https://sp.example/mc?a=1&b="2"')
    monkeypatch.setenv("MC_SAML_ACS_URL", "http://testserver/api/v1/auth/saml/acs")
    monkeypatch.setenv("MC_SAML_ALLOW_UNSIGNED", "1")
    monkeypatch.setenv("MC_SAML_ALLOW_IDP_INITIATED", "1")

    meta = saml_mod.sp_metadata_xml()
    assert "&amp;" in meta and "&quot;" in meta

    # Missing Conditions when MC_SAML_SP_ENTITY_ID is configured must fail
    no_cond_xml = """<?xml version="1.0"?>
<samlp:Response xmlns:samlp="urn:oasis:names:tc:SAML:2.0:protocol"
  xmlns:saml="urn:oasis:names:tc:SAML:2.0:assertion">
  <saml:Assertion ID="_missing_cond">
    <saml:Issuer>https://idp.example</saml:Issuer>
    <saml:Subject><saml:NameID>u1</saml:NameID></saml:Subject>
  </saml:Assertion>
</samlp:Response>"""
    r_nocond = client.post(
        "/api/v1/auth/saml/acs",
        data={"SAMLResponse": base64.b64encode(no_cond_xml.encode()).decode()},
        follow_redirects=False,
    )
    assert r_nocond.status_code == 400

    # Destination mismatch must fail
    now = datetime.now(timezone.utc)
    nb = (now - timedelta(minutes=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    na = (now + timedelta(minutes=10)).strftime("%Y-%m-%dT%H:%M:%SZ")
    bad_dest_xml = f"""<?xml version="1.0"?>
<samlp:Response xmlns:samlp="urn:oasis:names:tc:SAML:2.0:protocol"
  xmlns:saml="urn:oasis:names:tc:SAML:2.0:assertion"
  Destination="https://wrong.example/acs">
  <saml:Assertion ID="_bad_dest">
    <saml:Issuer>https://idp.example</saml:Issuer>
    <saml:Conditions NotBefore="{nb}" NotOnOrAfter="{na}">
      <saml:AudienceRestriction>
        <saml:Audience>http://testserver/api/v1/auth/saml/acs</saml:Audience>
      </saml:AudienceRestriction>
    </saml:Conditions>
    <saml:Subject><saml:NameID>u1</saml:NameID></saml:Subject>
  </saml:Assertion>
</samlp:Response>"""
    assert (
        client.post(
            "/api/v1/auth/saml/acs",
            data={"SAMLResponse": base64.b64encode(bad_dest_xml.encode()).decode()},
            follow_redirects=False,
        ).status_code
        == 400
    )

    valid_xml = f"""<?xml version="1.0"?>
<samlp:Response xmlns:samlp="urn:oasis:names:tc:SAML:2.0:protocol"
  xmlns:saml="urn:oasis:names:tc:SAML:2.0:assertion"
  Destination="http://testserver/api/v1/auth/saml/acs">
  <saml:Assertion ID="_assertion_once_1">
    <saml:Issuer>https://idp.example</saml:Issuer>
    <saml:Conditions NotBefore="{nb}" NotOnOrAfter="{na}">
      <saml:AudienceRestriction>
        <saml:Audience>http://testserver/api/v1/auth/saml/acs</saml:Audience>
      </saml:AudienceRestriction>
    </saml:Conditions>
    <saml:Subject>
      <saml:NameID>u_once</saml:NameID>
      <saml:SubjectConfirmation>
        <saml:SubjectConfirmationData Recipient="http://testserver/api/v1/auth/saml/acs" NotOnOrAfter="{na}"/>
      </saml:SubjectConfirmation>
    </saml:Subject>
  </saml:Assertion>
</samlp:Response>"""
    b64_valid = base64.b64encode(valid_xml.encode()).decode()
    r_ok = client.post(
        "/api/v1/auth/saml/acs",
        data={"SAMLResponse": b64_valid},
        follow_redirects=False,
    )
    assert r_ok.status_code == 302
    assert "mc_refresh=" in r_ok.headers.get("set-cookie", "")
    # Replay of same Assertion ID must fail
    r_replay = client.post(
        "/api/v1/auth/saml/acs",
        data={"SAMLResponse": b64_valid},
        follow_redirects=False,
    )
    assert r_replay.status_code == 400

    # OIDC one-time state nonce + refresh cookie on callback
    monkeypatch.setenv("MC_OIDC_ENABLED", "1")
    monkeypatch.setenv("MC_OIDC_ISSUER", "https://idp.example")
    monkeypatch.setenv("MC_OIDC_CLIENT_ID", "mc-client")
    monkeypatch.setenv("MC_OIDC_CLIENT_SECRET", "secret")
    oidc_mod.reset_oidc_cache()
    monkeypatch.setattr(
        oidc_mod,
        "get_discovery",
        lambda force=False: {
            "issuer": "https://idp.example",
            "authorization_endpoint": "https://idp.example/auth",
            "token_endpoint": "https://idp.example/token",
            "jwks_uri": "https://idp.example/jwks",
        },
    )
    monkeypatch.setattr(oidc_mod, "_exchange_code", lambda _c: {"id_token": "tok"})
    monkeypatch.setattr(
        oidc_mod,
        "_decode_id_token",
        lambda _t, **_k: {"sub": "oidc-sub-9", "preferred_username": "oidc_u9"},
    )
    start_res = client.get("/api/v1/auth/oidc/start", follow_redirects=False)
    assert start_res.status_code == 302
    st_cookie = start_res.cookies.get("mc_oidc_state")
    assert st_cookie
    cb1 = client.get(
        f"/api/v1/auth/oidc/callback?code=c1&state={st_cookie}",
        follow_redirects=False,
    )
    assert cb1.status_code == 302
    assert "mc_refresh=" in cb1.headers.get("set-cookie", "")
    # Replaying the same state must fail
    cb2 = client.get(
        f"/api/v1/auth/oidc/callback?code=c1&state={st_cookie}",
        follow_redirects=False,
    )
    assert cb2.status_code == 400


def test_artifact_authoring_sidecars_excluded_and_unscoped_dedup_isolated(
    tmp_path: Path, client: TestClient
):
    from autopilot_platform.platform.artifacts.artifact_manifest import (
        compute_artifact_content_sha256,
        validate_artifact_manifest,
    )
    from autopilot_platform.platform.artifacts.app_builds import _try_parse_xapk_manifest

    proj_dir = tmp_path / "pkg"
    proj_dir.mkdir()
    (proj_dir / "smoke.tc.yaml").write_text("name: smoke\nsteps: []\n", encoding="utf-8")
    expected_sha = compute_artifact_content_sha256(proj_dir)
    # Adding authoring sidecars must NOT alter content sha256 or invalidate manifest
    (proj_dir / "_authoring_release.json").write_text('{"approved": true}', encoding="utf-8")
    (proj_dir / "_authoring_trace.json").write_text('{"trace": []}', encoding="utf-8")
    (proj_dir / "smoke.authoring.trace.json").write_text('{"steps": []}', encoding="utf-8")
    manifest = {
        "schema_version": "1.0",
        "artifact_version": "1",
        "project_id": "proj-a",
        "sha256": expected_sha,
        "required_runtime_version": "0.1.0",
        "required_capabilities": ["web"],
        "case_index": [{"relative_path": "smoke.tc.yaml"}],
    }
    (proj_dir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    res = validate_artifact_manifest(str(proj_dir), expected_project_id="proj-a")
    assert res["status"] == "valid", res

    # XAPK >2MB manifest.json zip-bomb guard returns empty without reading full entry
    oversized_xapk = tmp_path / "bomb.xapk"
    with zipfile.ZipFile(oversized_xapk, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("manifest.json", " " * (2 * 1024 * 1024 + 64))
    assert _try_parse_xapk_manifest(oversized_xapk) == ("", "", "", 0)

    # Unscoped dedup query includes uploaded_by
    from autopilot_platform.platform.artifacts.users_artifacts import save_artifact_zip

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("smoke.tc.yaml", "name: smoke\nsteps: []\n")
    zip_bytes = buf.getvalue()
    factory = session_factory()
    assert factory is not None
    with factory() as db:
        a1 = save_artifact_zip(
            db,
            upload_name="p.zip",
            data=zip_bytes,
            display_name="A1",
            uploaded_by="alice",
            project_id="",
        )
        a2 = save_artifact_zip(
            db,
            upload_name="p.zip",
            data=zip_bytes,
            display_name="A2",
            uploaded_by="bob",
            project_id="",
        )
        assert a1.id != a2.id
        assert a2.reused is False
    _ = client


def test_job_logs_acl_size_cap_cancelled_nack_and_retry_dep_chain(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
):
    ctx = _setup_two_orgs(client)
    ah, admin_a, user_b = ctx["platform_admin"], ctx["admin_a"], ctx["user_b"]

    # Provision scoped runners for org-a and org-b
    ra = client.post(
        "/api/v1/runners/provision",
        headers=admin_a,
        json={"runner_id": "runner-a", "org_id": "org-a", "project_ids": ["proj-a"]},
    ).json()
    rb = client.post(
        "/api/v1/runners/provision",
        headers=user_b,
        json={"runner_id": "runner-b", "org_id": "org-b", "project_ids": ["proj-b"]},
    ).json()
    tok_a = {"X-API-Token": ra["api_token"]}
    tok_b = {"X-API-Token": rb["api_token"]}

    for rid, th, udid in (("runner-a", tok_a, "emulator-5554"), ("runner-b", tok_b, "emulator-5554")):
        assert (
            client.post(
                "/api/v1/runners/heartbeat",
                headers=th,
                json={
                    "runner_id": rid,
                    "capabilities": ["android", "web"],
                    "inventory": [{"udid": udid, "platform": "android", "name": udid}],
                    "devices": [{"udid": udid, "platform": "android", "name": udid}],
                },
            ).status_code
            == 200
        )

    # Cross-org same UDID ("emulator-5554") must NOT mark either org's device as conflict or leak runner IDs
    devs_a = client.get("/api/v1/devices", headers=admin_a).json()["items"]
    assert len(devs_a) == 1
    assert devs_a[0]["state"] == "ready"
    assert devs_a[0]["conflict"] is False
    assert "runner-b" not in (devs_a[0].get("health_note") or "")
    assert not devs_a[0].get("alt_runner_ids")

    # Raw project_dir blocked for non-admin in production / behind proxy
    monkeypatch.setenv("MC_BEHIND_HTTPS_PROXY", "1")
    denied_raw = client.post(
        "/api/v1/jobs",
        headers=admin_a,
        json={"project_id": "proj-a", "name": "raw", "project_dir": "/etc", "platform": "web"},
    )
    assert denied_raw.status_code == 403
    monkeypatch.delenv("MC_BEHIND_HTTPS_PROXY", raising=False)

    # Create job on emulator-5554 in org-a, claim, cancel, then nack -> device busy must be cleared!
    j_mobile = client.post(
        "/api/v1/jobs",
        headers=admin_a,
        json={
            "project_id": "proj-a",
            "name": "mob",
            "project_dir": "/tmp/a",
            "platform": "android",
            "device_udids": ["emulator-5554"],
        },
    ).json()["id"]
    claimed = client.post("/api/v1/jobs/claim?runner_id=runner-a", headers=tok_a).json()
    assert claimed["id"] == j_mobile
    assert client.post(f"/api/v1/jobs/{j_mobile}/cancel", headers=admin_a).status_code == 200
    nacked = client.post(f"/api/v1/jobs/{j_mobile}/nack?runner_id=runner-a", headers=tok_a)
    assert nacked.status_code == 200
    factory = session_factory()
    assert factory is not None
    with factory() as db:
        dev_a = db.scalar(
            select(DeviceRow).where(DeviceRow.runner_id == "runner-a", DeviceRow.udid == "emulator-5554")
        )
        jrow = db.get(JobRow, j_mobile)
        assert dev_a is not None and dev_a.busy_job_id is None
        assert jrow is not None and jrow.cancel_ack_at is not None

    # Scoped runner-b cannot read org-a job logs; >8MB log upload returns 413
    j_log = client.post(
        "/api/v1/jobs",
        headers=admin_a,
        json={"project_id": "proj-a", "name": "logjob", "project_dir": "/tmp/a", "platform": "web"},
    ).json()["id"]
    claim_log = client.post("/api/v1/jobs/claim?runner_id=runner-a", headers=tok_a).json()
    assert claim_log["id"] == j_log
    assert (
        client.post(
            f"/api/v1/jobs/{j_log}/logs?runner_id=runner-a",
            headers={**tok_a, "Content-Type": "text/plain"},
            content=b"hello-org-a\n",
        ).status_code
        == 200
    )
    assert client.get(f"/api/v1/jobs/{j_log}/logs", headers=tok_b).status_code == 403
    assert client.get(f"/api/v1/jobs/{j_log}/logs", headers=tok_a).status_code == 200
    too_big = client.post(
        f"/api/v1/jobs/{j_log}/logs?runner_id=runner-a",
        headers={**tok_a, "Content-Type": "text/plain"},
        content=b"x" * (8 * 1024 * 1024 + 16),
    )
    assert too_big.status_code == 413
    client.post(
        f"/api/v1/jobs/{j_log}/complete?runner_id=runner-a",
        headers=tok_a,
        json={"status": "succeeded"},
    )

    # Dependency retry chain: A fails -> B fails -> retry A -> retry B remaps depends_on to A_retry
    ja = client.post(
        "/api/v1/jobs",
        headers=admin_a,
        json={"project_id": "proj-a", "name": "dep-a", "project_dir": "/tmp/a", "platform": "web"},
    ).json()["id"]
    jb = client.post(
        "/api/v1/jobs",
        headers=admin_a,
        json={
            "project_id": "proj-a",
            "name": "dep-b",
            "project_dir": "/tmp/a",
            "platform": "web",
            "depends_on": [ja],
        },
    ).json()["id"]
    assert client.post("/api/v1/jobs/claim?runner_id=runner-a", headers=tok_a).json()["id"] == ja
    client.post(f"/api/v1/jobs/{ja}/complete?runner_id=runner-a", headers=tok_a, json={"status": "failed"})
    assert client.get(f"/api/v1/jobs/{jb}", headers=admin_a).json()["status"] == "failed"

    ja_retry = client.post(f"/api/v1/jobs/{ja}/retry", headers=admin_a).json()
    jb_retry = client.post(f"/api/v1/jobs/{jb}/retry", headers=admin_a).json()
    assert jb_retry["depends_on"] == [ja_retry["id"]]
    _ = ah


def test_org_invite_policy_audit_org_attribution_and_design_stats_isolation(client: TestClient):
    ctx = _setup_two_orgs(client)
    ah, admin_a, owner_a, user_b = (
        ctx["platform_admin"],
        ctx["admin_a"],
        ctx["owner_a"],
        ctx["user_b"],
    )

    # Default members_can_invite=False: project:owner (org:member) cannot create public invite
    denied_inv = client.post(
        "/api/v1/projects/proj-a/invites",
        headers=owner_a,
        json={"role": "member", "max_uses": 2},
    )
    assert denied_inv.status_code == 403

    # Org admin CAN create invite; existing member with >= role accepting does NOT consume use_count
    inv = client.post(
        "/api/v1/projects/proj-a/invites",
        headers=admin_a,
        json={"role": "member", "max_uses": 1},
    )
    assert inv.status_code == 200, inv.text
    tok = inv.json()["token"]

    acc_existing = client.post(f"/api/v1/invites/{tok}/accept", headers=owner_a)
    assert acc_existing.status_code == 200
    inv_list = client.get("/api/v1/projects/proj-a/invites", headers=admin_a).json()["items"]
    assert inv_list[0]["use_count"] == 0

    # Platform admin operating on proj-b while sending X-Org-Id: org-a attributes audit to org-b!
    req_b = client.post(
        "/api/v1/design/requirements",
        headers={**ah, "X-Org-Id": "org-a"},
        json={"project_id": "proj-b", "title": "Org B Req", "content": "secret"},
    )
    assert req_b.status_code == 200
    req_b_id = req_b.json()["id"]

    factory = session_factory()
    assert factory is not None
    with factory() as db:
        arow = db.scalar(
            select(AuditLogRow).where(
                AuditLogRow.action == "design.requirement.create",
                AuditLogRow.resource_id == req_b_id,
            )
        )
        assert arow is not None
        assert arow.org_id == "org-b"

    # Org A user querying /design/stats does NOT see Org B's design.requirement.create event
    stats_a = client.get("/api/v1/design/stats", headers=owner_a, params={"project_id": "proj-a"}).json()
    assert stats_a["usage"]["action_counts"].get("design.requirement.create", 0) == 0

    stats_b = client.get("/api/v1/design/stats", headers=user_b, params={"project_id": "proj-b"}).json()
    assert stats_b["usage"]["action_counts"].get("design.requirement.create", 0) == 1


def test_ai_gateway_usage_anthropic_autodetect_ssrf_and_case_semantic_update(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
):
    from autopilot_platform.platform.ai import ai_client, ai_config, ai_usage
    from autopilot_platform.platform.rag.embedder_factory import get_embedder

    ctx = _setup_two_orgs(client)
    ah, owner_a = ctx["platform_admin"], ctx["owner_a"]

    # 1. Anthropic usage includes cache_read + cache_creation in prompt_tokens; stream merges usage
    u_start = ai_usage.extract_usage(
        {
            "usage": {
                "input_tokens": 20,
                "cache_read_input_tokens": 500,
                "cache_creation_input_tokens": 80,
                "output_tokens": 0,
            }
        }
    )
    assert u_start["prompt_tokens"] == 600
    assert u_start["cached_tokens"] == 500
    assert u_start["cache_write_tokens"] == 80
    u_delta = ai_usage.extract_usage({"usage": {"output_tokens": 45}})
    merged = ai_client._merge_stream_usage(u_start, u_delta)
    assert merged["prompt_tokens"] == 600
    assert merged["cached_tokens"] == 500
    assert merged["cache_write_tokens"] == 80
    assert merged["completion_tokens"] == 45
    assert merged["total_tokens"] == 645

    # 2. Anthropic auto-detection when AP_AI_PROVIDER unset + HashingEmbedder even when base_url ends with /v1
    for k in ("AP_AI_PROVIDER", "MC_AI_PROVIDER", "AP_AI_API_KEY", "OPENAI_API_KEY", "AP_EMBEDDING_BASE_URL"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test123")
    monkeypatch.setenv("AP_AI_BASE_URL", "https://api.anthropic.com/v1")
    assert ai_config.ai_provider() == "anthropic"
    emb = get_embedder()
    assert emb.name != "openai_embeddings_v1"

    # 3. Non-admin base_url redaction in /design/config, /design/config/export, /design/chat/options
    assert client.get("/api/v1/design/config", headers=owner_a).json()["values"]["AP_AI_BASE_URL"] == ""
    assert client.get("/api/v1/design/config/export", headers=owner_a).json()["values"]["AP_AI_BASE_URL"] == ""
    assert client.get("/api/v1/design/chat/options", headers=owner_a).json()["base_url"] == ""
    assert client.get("/api/v1/design/chat/options", headers=ah).json()["base_url"] == "https://api.anthropic.com/v1"

    # 4. SSRF & API key re-entry on AP_AI_BASE_URL host change
    ssrf = client.put(
        "/api/v1/ops/config",
        headers=ah,
        json={"values": {"AP_AI_BASE_URL": "http://169.254.169.254/latest/meta-data", "AP_AI_API_KEY": "sk-new"}},
    )
    assert ssrf.status_code == 400
    hijack = client.put(
        "/api/v1/ops/config",
        headers=ah,
        json={"values": {"AP_AI_BASE_URL": "https://evil-llm.example/v1", "AP_AI_API_KEY": "********"}},
    )
    assert hijack.status_code == 400

    # 5. Non-admin model validation on /ops/ai/chat & URL sanitization on /ops/ai/codegen 503
    bad_model = client.post(
        "/api/v1/ops/ai/chat",
        headers=owner_a,
        json={"message": "hi", "model": "unauthorized-custom-model-999"},
    )
    assert bad_model.status_code == 400

    def _boom(*_a, **_k):
        raise RuntimeError("ConnectError for url 'https://internal-gw.corp.local:8443/v1/messages' key=sk-secret999")

    monkeypatch.setattr(ai_client, "chat_completions", _boom)
    cg = client.post(
        "/api/v1/ops/ai/codegen",
        headers=owner_a,
        json={"prompt": "click login", "project_id": "proj-a"},
    )
    assert cg.status_code == 503
    assert "internal-gw.corp.local" not in cg.text
    assert "sk-secret999" not in cg.text

    # 6. LogicalCase semantic diff (CaseEditDrawer priority-only save keeps APPROVED & revision_id)
    #    and terminal PUBLISHED/DEPRECATED guard against plain automation_status overwrite
    created_case = client.post(
        "/api/v1/design/logical-cases",
        headers=owner_a,
        json={
            "project_id": "proj-a",
            "title": "Login Case",
            "logical_steps": ["点击登录按钮"],
            "expected_results": ["应显示首页"],
            "review_status": "APPROVED",
            "automation_status": "PUBLISHED",
        },
    )
    assert created_case.status_code == 200, created_case.text
    case_body = created_case.json()
    cid = case_body["logical_case_id"]
    rev = case_body["revision_id"]

    # Simulate CaseEditDrawer payload: priority changed to P0, intent_steps cloned with full UI defaults
    drawer_steps = [
        {
            **s,
            "channel": s.get("channel") or "ui",
            "value": s.get("value") or "",
            "platform_hint": s.get("platform_hint") or "any",
            "expected_result": s.get("expected_result") or "",
        }
        for s in case_body["intent_steps"]
    ]
    patched = client.patch(
        f"/api/v1/design/logical-cases/{cid}",
        headers=owner_a,
        json={"title": "Login Case", "priority": "P0", "intent_steps": drawer_steps},
    )
    assert patched.status_code == 200, patched.text
    assert patched.json()["priority"] == "P0"
    assert patched.json()["revision_id"] == rev
    assert patched.json()["review_status"] == "APPROVED"
    assert patched.json()["automation_status"] == "PUBLISHED"

    # Plain automation_status PATCH cannot downgrade PUBLISHED to DEBUGGING
    downgrade_pub = client.patch(
        f"/api/v1/design/logical-cases/{cid}",
        headers=owner_a,
        json={"automation_status": "DEBUGGING", "expected_revision_id": rev},
    )
    assert downgrade_pub.status_code == 400

    # Explicit lifecycle transition PUBLISHED -> DEPRECATED is allowed
    deprecate_pub = client.patch(
        f"/api/v1/design/logical-cases/{cid}",
        headers=owner_a,
        json={"automation_status": "DEPRECATED", "expected_revision_id": rev},
    )
    assert deprecate_pub.status_code == 200
    assert deprecate_pub.json()["automation_status"] == "DEPRECATED"


def test_alembic_head_indexes_and_init_platform_clear_data(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    from sqlalchemy import create_engine, text
    from tools import init_platform

    db_path = tmp_path / "clear_data_test.db"
    url = f"sqlite:///{db_path.as_posix()}"
    monkeypatch.setenv("MC_DATA_DIR", str(tmp_path / "cdata"))
    monkeypatch.setenv("MC_DATABASE_URL", url)
    monkeypatch.setenv("MC_RUNTIME_CONFIG", str(tmp_path / "cdata" / "mc_runtime_config.json"))
    monkeypatch.setenv("MC_SCHEDULE_ENABLED", "0")
    reset_engine()

    assert init_platform.cmd_init(with_config=False, with_vector=False) == 0
    eng = create_engine(url)
    try:
        insp = inspect(eng)
        art_idx = {ix["name"] for ix in insp.get_indexes("artifacts")}
        drs_idx = {ix["name"] for ix in insp.get_indexes("device_remote_sessions")}
        assert "ix_artifacts_sha256" in art_idx
        assert "uq_device_remote_session_active" in drs_idx
        assert "ix_device_remote_sessions_reservation_id" in drs_idx

        # Insert FK-linked rows (org -> project -> member) and verify clear-data preserves alembic_version & users
        from autopilot_platform.platform.core.models import (
            OrganizationMemberRow,
            OrganizationRow,
            ProjectMemberRow,
            ProjectRow,
        )
        from sqlalchemy.orm import Session

        with Session(eng) as s:
            uid = s.execute(text("SELECT id FROM users LIMIT 1")).scalar_one()
            s.add(OrganizationRow(id="o1", name="O1", description="", created_by="admin", policies_json="{ }"))
            s.flush()
            s.add(OrganizationMemberRow(id="om1", org_id="o1", user_id=uid, role="owner"))
            s.add(ProjectRow(id="p1", name="P1", description="", owner_user_id=uid, org_id="o1"))
            s.flush()
            s.add(ProjectMemberRow(id="pm1", project_id="p1", user_id=uid, role="owner"))
            s.commit()

        assert init_platform.cmd_clear_data(yes=True, keep_admin=True) == 0
        from alembic.config import Config as AlembicConfig
        from alembic.script import ScriptDirectory

        alembic_cfg = AlembicConfig(str(Path(__file__).resolve().parents[1] / "alembic.ini"))
        expected_head = ScriptDirectory.from_config(alembic_cfg).get_current_head()
        assert expected_head
        with eng.connect() as conn:
            ver = conn.execute(text("SELECT version_num FROM alembic_version")).scalar_one()
            assert ver == expected_head
            assert conn.execute(text("SELECT COUNT(*) FROM projects")).scalar_one() == 0
            assert conn.execute(text("SELECT COUNT(*) FROM organizations")).scalar_one() == 0
            assert conn.execute(text("SELECT COUNT(*) FROM users")).scalar_one() == 1
    finally:
        eng.dispose()
        reset_engine()
