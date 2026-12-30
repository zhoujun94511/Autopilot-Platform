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
from autopilot_platform.platform.core.db import reset_engine, session_factory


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

def _db():
    f = session_factory()
    assert f is not None
    return f()


def _user(db, name="reuse_u"):
    from autopilot_platform.platform.core.models import UserRow, new_id

    u = UserRow(id=new_id(), username=name, password_hash="x", role="operator", disabled=False)
    db.add(u)
    db.commit()
    return u


def _active(db, user_id):
    from sqlalchemy import select

    from autopilot_platform.platform.core.models import RefreshTokenRow

    return list(
        db.scalars(
            select(RefreshTokenRow).where(
                RefreshTokenRow.user_id == user_id, RefreshTokenRow.revoked.is_(False)
            )
        ).all()
    )


def test_reuse_of_rotated_token_revokes_family(client):
    from autopilot_platform.platform.identity import session_tokens as st

    db = _db()
    try:
        u = _user(db)
        t0 = st.issue_session(db, u).refresh_token
        t1 = st.refresh_session(db, t0).refresh_token
        t2 = st.refresh_session(db, t1).refresh_token
        other = st.issue_session(db, u).refresh_token  # another active token of the user
        assert len(_active(db, u.id)) == 2
        with pytest.raises(PermissionError):
            st.refresh_session(db, t0)  # replay of rotated token
        assert _active(db, u.id) == []
        for tok in (t2, other):
            with pytest.raises(PermissionError):
                st.refresh_session(db, tok)
    finally:
        db.close()


def test_plain_logout_revoked_token_does_not_revoke_others(client):
    from autopilot_platform.platform.identity import session_tokens as st

    db = _db()
    try:
        u = _user(db, "logout_u")
        a = st.issue_session(db, u).refresh_token
        b = st.issue_session(db, u).refresh_token
        st.revoke_refresh_token(db, a)
        with pytest.raises(PermissionError):
            st.refresh_session(db, a)
        assert len(_active(db, u.id)) == 1
        st.refresh_session(db, b)  # still usable
    finally:
        db.close()
