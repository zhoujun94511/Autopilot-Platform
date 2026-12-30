"""OIDC（Authorization Code）登录：发现文档 → 授权 → 换票 → 绑定/建用户 → 发平台 JWT。"""

from __future__ import annotations

import hashlib
import logging
import secrets
import threading
import time
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlencode

import httpx
import jwt
from jwt import PyJWKClient
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from autopilot_platform.core.schemas import TokenOut

from ..core import api_messages as msg
from ..core.models import UserRow, new_id
from ..core.security import hash_password
from ..core.settings import (
    jwt_secret,
    oidc_auto_provision,
    oidc_client_id,
    oidc_client_secret,
    oidc_default_role,
    oidc_enabled,
    oidc_frontend_redirect,
    oidc_issuer,
    oidc_redirect_uri,
    oidc_scopes,
)

logger = logging.getLogger(__name__)

_discovery_cache: dict[str, Any] | None = None
_discovery_at: float = 0.0
_DISCOVERY_TTL = 3600.0
_STATE_LOCK = threading.Lock()
_CONSUMED_STATE_NONCES: dict[str, float] = {}
_MAX_CONSUMED_STATES = 4096
_OIDC_STATE_DB_PREFIX = "oidc_st:"
_JWKS_CLIENTS: dict[str, PyJWKClient] = {}
_JWKS_LOCK = threading.Lock()
_JWKS_MAX_CLIENTS = 16


def _resolve_db_session(db: Session | None) -> tuple[Session | None, bool]:
    if db is not None:
        return db, False
    try:
        from ..core.db import session_factory

        factory = session_factory()
        if factory is None:
            return None, False
        return factory(), True
    except (ImportError, OSError, RuntimeError, TypeError, ValueError):
        return None, False


def _consume_state_nonce_db(nonce: str, *, exp_ts: float, db: Session | None = None) -> None:
    sess, owns = _resolve_db_session(db)
    if sess is None:
        return
    try:
        from sqlalchemy import delete

        from ..core.models import OpsLockRow

        digest = hashlib.sha256(nonce.encode("utf-8")).hexdigest()[:50]
        key = f"{_OIDC_STATE_DB_PREFIX}{digest}"
        now_dt = datetime.now(timezone.utc)
        exp_dt = datetime.fromtimestamp(exp_ts, tz=timezone.utc)
        sess.execute(
            delete(OpsLockRow).where(
                OpsLockRow.name.like(f"{_OIDC_STATE_DB_PREFIX}%"),
                OpsLockRow.lease_until <= now_dt,
            )
        )
        if sess.get(OpsLockRow, key) is not None:
            raise ValueError(msg.AUTH_OIDC_INVALID_STATE)
        sess.add(
            OpsLockRow(
                name=key,
                holder="oidc",
                lease_until=exp_dt,
                updated_at=now_dt,
            )
        )
        sess.commit()
    except ValueError:
        sess.rollback()
        raise
    except IntegrityError as exc:
        sess.rollback()
        raise ValueError(msg.AUTH_OIDC_INVALID_STATE) from exc
    except Exception:  # noqa: BLE001
        sess.rollback()
    finally:
        if owns:
            sess.close()


def oidc_status() -> dict[str, Any]:
    return {
        "enabled": oidc_enabled() and bool(oidc_issuer() and oidc_client_id()),
        "issuer": oidc_issuer() if oidc_enabled() else "",
    }


def _require_configured() -> None:
    if not oidc_enabled():
        raise RuntimeError(msg.AUTH_OIDC_DISABLED)
    if not oidc_issuer() or not oidc_client_id() or not oidc_client_secret():
        raise RuntimeError(msg.AUTH_OIDC_CONFIG_REQUIRED)


def get_discovery(*, force: bool = False) -> dict[str, Any]:
    global _discovery_cache, _discovery_at
    _require_configured()
    now = time.time()
    if not force and _discovery_cache and (now - _discovery_at) < _DISCOVERY_TTL:
        return _discovery_cache
    url = f"{oidc_issuer()}/.well-known/openid-configuration"
    with httpx.Client(timeout=15.0) as client:
        r = client.get(url)
        r.raise_for_status()
        data = r.json()
    _discovery_cache = data
    _discovery_at = now
    return data


def reset_oidc_cache() -> None:
    global _discovery_cache, _discovery_at
    _discovery_cache = None
    _discovery_at = 0.0
    with _STATE_LOCK:
        _CONSUMED_STATE_NONCES.clear()
    with _JWKS_LOCK:
        _JWKS_CLIENTS.clear()
    sess, owns = _resolve_db_session(None)
    if sess is not None:
        try:
            from sqlalchemy import delete

            from ..core.models import OpsLockRow

            sess.execute(
                delete(OpsLockRow).where(OpsLockRow.name.like(f"{_OIDC_STATE_DB_PREFIX}%"))
            )
            sess.commit()
        except Exception:  # noqa: BLE001
            sess.rollback()
        finally:
            if owns:
                sess.close()


def make_state(*, cookie_bound: bool = False) -> str:
    """签名 state（含随机 nonce + 过期），配合单次消费缓存防重放。"""
    now = int(time.time())
    payload: dict[str, Any] = {
        "n": secrets.token_urlsafe(16),
        "nn": secrets.token_urlsafe(24),  # OIDC id_token nonce
        "exp": now + 600,
        "iat": now,
    }
    if cookie_bound:
        payload["cb"] = 1
    return jwt.encode(payload, jwt_secret(), algorithm="HS256")


def state_oidc_nonce(state: str) -> str:
    """Nonce bound to a (signed) state; sent to the IdP and checked in the id_token."""
    try:
        payload = jwt.decode(state, jwt_secret(), algorithms=["HS256"])
    except jwt.PyJWTError as exc:
        raise ValueError(msg.AUTH_OIDC_INVALID_STATE) from exc
    return str(payload.get("nn") or "")


def is_cookie_bound_state(state: str) -> bool:
    try:
        payload = jwt.decode(state, jwt_secret(), algorithms=["HS256"])
    except jwt.PyJWTError:
        return False
    return bool(payload.get("cb"))


def verify_state(state: str, *, consume: bool = True, db: Session | None = None) -> None:
    try:
        payload = jwt.decode(state, jwt_secret(), algorithms=["HS256"])
    except jwt.PyJWTError as exc:
        raise ValueError(msg.AUTH_OIDC_INVALID_STATE) from exc
    now = time.time()
    exp = int(payload.get("exp") or 0)
    if exp < int(now):
        raise ValueError(msg.AUTH_OIDC_STATE_EXPIRED)
    nonce = str(payload.get("n") or "").strip()
    if not nonce:
        raise ValueError(msg.AUTH_OIDC_INVALID_STATE)
    if consume:
        exp_ts = float(max(exp, int(now) + 600))
        with _STATE_LOCK:
            expired = [k for k, e in _CONSUMED_STATE_NONCES.items() if e <= now]
            for k in expired:
                del _CONSUMED_STATE_NONCES[k]
            if nonce in _CONSUMED_STATE_NONCES:
                raise ValueError(msg.AUTH_OIDC_INVALID_STATE)
        _consume_state_nonce_db(nonce, exp_ts=exp_ts, db=db)
        with _STATE_LOCK:
            if nonce in _CONSUMED_STATE_NONCES:
                raise ValueError(msg.AUTH_OIDC_INVALID_STATE)
            if len(_CONSUMED_STATE_NONCES) >= _MAX_CONSUMED_STATES:
                oldest = min(_CONSUMED_STATE_NONCES, key=_CONSUMED_STATE_NONCES.__getitem__)
                del _CONSUMED_STATE_NONCES[oldest]
            _CONSUMED_STATE_NONCES[nonce] = exp_ts


def build_authorize_url(*, state: str | None = None, cookie_bound: bool = False) -> tuple[str, str]:
    disc = get_discovery()
    auth_ep = disc.get("authorization_endpoint")
    if not auth_ep:
        raise RuntimeError("OIDC discovery missing authorization_endpoint")
    st = state or make_state(cookie_bound=cookie_bound)
    q = urlencode(
        {
            "response_type": "code",
            "client_id": oidc_client_id(),
            "redirect_uri": oidc_redirect_uri(),
            "scope": oidc_scopes(),
            "state": st,
            "nonce": state_oidc_nonce(st),
        }
    )
    return f"{auth_ep}?{q}", st


def _exchange_code(code: str) -> dict[str, Any]:
    disc = get_discovery()
    token_ep = disc.get("token_endpoint")
    if not token_ep:
        raise RuntimeError("OIDC discovery missing token_endpoint")
    data = {
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": oidc_redirect_uri(),
        "client_id": oidc_client_id(),
        "client_secret": oidc_client_secret(),
    }
    with httpx.Client(timeout=20.0) as client:
        r = client.post(token_ep, data=data)
        if r.status_code >= 400:
            raise ValueError(f"token exchange failed: {r.status_code} {r.text[:300]}")
        return r.json()


def _get_jwks_client(jwks_uri: str) -> PyJWKClient:
    with _JWKS_LOCK:
        client = _JWKS_CLIENTS.get(jwks_uri)
        if client is None:
            if len(_JWKS_CLIENTS) >= _JWKS_MAX_CLIENTS:
                _JWKS_CLIENTS.pop(next(iter(_JWKS_CLIENTS)))
            client = PyJWKClient(jwks_uri)
            _JWKS_CLIENTS[jwks_uri] = client
        return client


def _decode_id_token(id_token: str, *, expected_nonce: str | None = None) -> dict[str, Any]:
    disc = get_discovery()
    jwks_uri = disc.get("jwks_uri")
    if not jwks_uri:
        raise RuntimeError("OIDC discovery missing jwks_uri")
    jwks = _get_jwks_client(str(jwks_uri))
    key = jwks.get_signing_key_from_jwt(id_token)
    issuer = disc.get("issuer") or oidc_issuer()
    claims = jwt.decode(
        id_token,
        key.key,
        algorithms=["RS256", "ES256", "RS384", "ES384", "RS512", "ES512"],
        audience=oidc_client_id(),
        issuer=issuer,
    )
    if expected_nonce is not None:
        got = claims.get("nonce")
        if (
            not expected_nonce
            or not isinstance(got, str)
            or not secrets.compare_digest(got, expected_nonce)
        ):
            raise ValueError("id_token nonce mismatch")
    return claims


def _username_from_claims(claims: dict[str, Any]) -> str:
    for key in ("preferred_username", "email", "name", "sub"):
        v = claims.get(key)
        if isinstance(v, str) and v.strip():
            # email → local part if needed, keep simple
            name = v.strip()
            if "@" in name and key == "email":
                name = name.split("@", 1)[0]
            # sanitize
            name = "".join(c if c.isalnum() or c in "._-" else "_" for c in name)[:64]
            if name:
                return name
    return f"oidc_{secrets.token_hex(4)}"


def resolve_or_create_user(db: Session, claims: dict[str, Any]) -> UserRow:
    sub = str(claims.get("sub") or "").strip()
    if not sub:
        raise ValueError("id_token missing sub")
    row = db.scalars(select(UserRow).where(UserRow.oidc_sub == sub)).first()
    if row is not None:
        return row

    username = _username_from_claims(claims)
    # 禁止仅凭同名/邮箱前缀自动绑定已有本地账号（防账号接管）
    existing = db.scalars(select(UserRow).where(UserRow.username == username)).first()
    if existing is not None:
        username = f"{username}_{secrets.token_hex(2)}"

    if not oidc_auto_provision():
        raise PermissionError(msg.AUTH_OIDC_USER_NOT_PROVISIONED)

    # 保证唯一用户名
    base = username
    n = 0
    while db.scalars(select(UserRow).where(UserRow.username == username)).first():
        n += 1
        username = f"{base}_{n}"

    row = UserRow(
        id=new_id(),
        username=username,
        password_hash=hash_password(secrets.token_urlsafe(24)),
        role=oidc_default_role(),
        oidc_sub=sub,
    )
    try:
        db.add(row)
        db.commit()
        db.refresh(row)
        return row
    except IntegrityError:
        db.rollback()
        raced = db.scalars(select(UserRow).where(UserRow.oidc_sub == sub)).first()
        if raced is not None:
            return raced
        raise


def complete_oidc_login(db: Session, *, code: str, state: str) -> TokenOut:
    verify_state(state, db=db)
    tokens = _exchange_code(code)
    id_token = tokens.get("id_token")
    if not id_token:
        raise ValueError("token response missing id_token")
    claims = _decode_id_token(str(id_token), expected_nonce=state_oidc_nonce(state))
    user = resolve_or_create_user(db, claims)
    from .session_tokens import issue_session

    return issue_session(db, user)


def frontend_success_redirect(
    token: TokenOut, *, include_refresh: bool = False
) -> str:
    """把短期 access 放进 URL fragment，避免进 access log / Referer；refresh 走 HttpOnly Cookie。"""
    base = oidc_frontend_redirect().strip() or "/"
    if "#" in base:
        base = base.split("#", 1)[0]
    base = base.rstrip("/") or ""
    params = {
        "oidc": "1",
        "access_token": token.access_token,
        "username": token.user.username,
        "role": token.user.role,
        "user_id": token.user.id,
    }
    if include_refresh and token.refresh_token:
        params["refresh_token"] = token.refresh_token
    q = urlencode(params)
    return f"{base}/#{q}" if base else f"/#{q}"
