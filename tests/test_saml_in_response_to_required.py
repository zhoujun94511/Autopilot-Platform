from __future__ import annotations

import os
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

pytest.importorskip("fastapi")
pytest.importorskip("sqlalchemy")

from fastapi.testclient import TestClient

from autopilot_platform.platform.app import create_app
from autopilot_platform.platform.core.db import reset_engine


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("MC_ARTIFACTS_DIR", str(tmp_path / "artifacts"))
    monkeypatch.setenv("MC_ADMIN_USER", "admin")
    monkeypatch.setenv("MC_ADMIN_PASSWORD", "admin")
    monkeypatch.setenv("MC_SCHEDULE_ENABLED", "0")
    monkeypatch.setenv("MC_RUNTIME_CONFIG", str(tmp_path / "rc.json"))
    monkeypatch.setenv("MC_JOB_LOGS_DIR", str(tmp_path / "job_logs"))
    reset_engine()
    app = create_app(database_url=f"sqlite:///{(tmp_path / 't.db').as_posix()}")
    with TestClient(app) as c:
        yield c
    reset_engine()
import base64
from datetime import datetime, timedelta, timezone

from autopilot_platform.platform.identity import saml as saml_mod


def _xml(aid, irt=None):
    now = datetime.now(timezone.utc)
    nb = (now - timedelta(minutes=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    na = (now + timedelta(minutes=10)).strftime("%Y-%m-%dT%H:%M:%SZ")
    acs = "http://testserver/api/v1/auth/saml/acs"
    attr = f' InResponseTo="{irt}"' if irt else ""
    xml = f"""<?xml version="1.0"?>
<samlp:Response xmlns:samlp="urn:oasis:names:tc:SAML:2.0:protocol"
  xmlns:saml="urn:oasis:names:tc:SAML:2.0:assertion" Destination="{acs}"{attr}>
  <saml:Assertion ID="{aid}">
    <saml:Issuer>https://idp.example</saml:Issuer>
    <saml:Conditions NotBefore="{nb}" NotOnOrAfter="{na}">
      <saml:AudienceRestriction><saml:Audience>{acs}</saml:Audience></saml:AudienceRestriction>
    </saml:Conditions>
    <saml:Subject><saml:NameID>u_irt</saml:NameID>
      <saml:SubjectConfirmation><saml:SubjectConfirmationData Recipient="{acs}" NotOnOrAfter="{na}"/></saml:SubjectConfirmation>
    </saml:Subject>
  </saml:Assertion>
</samlp:Response>"""
    return base64.b64encode(xml.encode()).decode()


@pytest.fixture()
def saml_env(monkeypatch, client):
    monkeypatch.setenv("MC_SAML_ENABLED", "1")
    monkeypatch.setenv("MC_SAML_IDP_SSO_URL", "https://idp.example/sso")
    monkeypatch.setenv("MC_SAML_IDP_ENTITY_ID", "https://idp.example")
    monkeypatch.setenv("MC_SAML_ACS_URL", "http://testserver/api/v1/auth/saml/acs")
    monkeypatch.setenv("MC_SAML_ALLOW_UNSIGNED", "1")
    monkeypatch.delenv("MC_SAML_ALLOW_IDP_INITIATED", raising=False)
    saml_mod.reset_saml_cache()
    return client


def _post(c, b64, cookie=None):
    if cookie:
        c.cookies.set("mc_saml_req_id", cookie, path="/")
    return c.post("/api/v1/auth/saml/acs", data={"SAMLResponse": b64}, follow_redirects=False)


def test_missing_cookie_rejected_by_default(saml_env):
    assert _post(saml_env, _xml("_a1", "_req1")).status_code == 400


def test_missing_in_response_to_rejected_with_cookie(saml_env):
    assert _post(saml_env, _xml("_a2"), cookie="_req2").status_code == 400


def test_mismatched_in_response_to_rejected(saml_env):
    assert _post(saml_env, _xml("_a3", "_other"), cookie="_req3").status_code == 400


def test_matching_in_response_to_accepted(saml_env):
    assert _post(saml_env, _xml("_a4", "_req4"), cookie="_req4").status_code == 302


def test_idp_initiated_allowed_with_flag(saml_env, monkeypatch):
    monkeypatch.setenv("MC_SAML_ALLOW_IDP_INITIATED", "1")
    assert _post(saml_env, _xml("_a5")).status_code == 302


def test_replay_store_failure_fails_closed_in_production(saml_env, monkeypatch):
    monkeypatch.setattr(saml_mod, "_resolve_db_session", lambda db: (None, False))
    monkeypatch.setenv("MC_ENV", "production")
    with pytest.raises(ValueError, match="fail closed"):
        saml_mod._consume_assertion_id("id:x", db=None)
    monkeypatch.setenv("MC_ENV", "dev")
    saml_mod._consume_assertion_id("id:x", db=None)  # in-memory fallback in dev


def test_replay_store_exception_fails_closed_in_production(saml_env, monkeypatch):
    class Boom:
        def execute(self, *a, **k):
            raise RuntimeError("db down")

        def rollback(self):
            pass

        def close(self):
            pass

    monkeypatch.setattr(saml_mod, "_resolve_db_session", lambda db: (Boom(), True))
    monkeypatch.setenv("MC_ENV", "prod")
    with pytest.raises(ValueError, match="fail closed"):
        saml_mod._consume_assertion_id("id:y", db=None)

