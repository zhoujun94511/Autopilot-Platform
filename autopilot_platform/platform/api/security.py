"""Security endpoints: AES-256-GCM transport handshake, crypto policy, and admin whitelist."""

from __future__ import annotations

import json
import os
import threading
import time
from collections import OrderedDict, deque
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel
from sqlalchemy.orm import Session

from autopilot_platform.core.aes_policy import get_aes_policy_store
from autopilot_platform.core.aes_transport import get_aes_session_key_store
from autopilot_platform.core.constants import API_V1_PREFIX

from ..auth import AuthContext, require_admin
from ..core.db import get_session
from ..core.request_context import client_ip_from_scope
from ..ops import audit as audit_svc

router = APIRouter(prefix=API_V1_PREFIX, tags=["security"])
security_router = router

_DEFAULT_HANDSHAKE_RATE_LIMIT = 120
_HANDSHAKE_WINDOW_SEC = 60.0
_HANDSHAKE_MAX_TRACKED_IPS = 4096
_handshake_rl_lock = threading.Lock()
_handshake_buckets: OrderedDict[str, deque[float]] = OrderedDict()


def _handshake_rate_limit_max() -> int:
    raw = os.environ.get("AP_AES_HANDSHAKE_RATE_LIMIT", "").strip()
    if not raw:
        return _DEFAULT_HANDSHAKE_RATE_LIMIT
    try:
        return int(raw)
    except ValueError:
        return _DEFAULT_HANDSHAKE_RATE_LIMIT


def reset_handshake_rate_limit() -> None:
    """Clear per-IP handshake rate-limit buckets (for unit tests)."""
    with _handshake_rl_lock:
        _handshake_buckets.clear()


def _enforce_handshake_rate_limit(request: Request) -> None:
    limit = _handshake_rate_limit_max()
    if limit <= 0:
        return
    client_ip = client_ip_from_scope(request.scope) or "unknown"
    now = time.monotonic()
    cutoff = now - _HANDSHAKE_WINDOW_SEC
    with _handshake_rl_lock:
        bucket = _handshake_buckets.get(client_ip)
        if bucket is None:
            bucket = deque()
            _handshake_buckets[client_ip] = bucket
        while bucket and bucket[0] <= cutoff:
            bucket.popleft()
        if len(bucket) >= limit:
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail="AES 握手请求过于频繁，请稍后重试",
            )
        bucket.append(now)
        _handshake_buckets.move_to_end(client_ip)
        while len(_handshake_buckets) > _HANDSHAKE_MAX_TRACKED_IPS:
            _handshake_buckets.popitem(last=False)


class AesHandshakeIn(BaseModel):
    mode: Literal["ecdh", "compat"] = "ecdh"
    client_pub_key: str | None = None


class AesWhitelistUpdateIn(BaseModel):
    enabled: bool | None = None
    enforce_required: bool | None = None
    whitelist_paths: list[str] | None = None
    encrypted_paths: list[str] | None = None


@router.post("/security/handshake")
def api_security_handshake(body: AesHandshakeIn, request: Request) -> dict[str, Any]:
    """Perform ECDH P-256 or compat handshake and return session key metadata with active policy."""
    _enforce_handshake_rate_limit(request)
    key_store = get_aes_session_key_store()
    if body.mode == "ecdh":
        if not (body.client_pub_key or "").strip():
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="ECDH 模式必须提供 client_pub_key",
            )
        try:
            session = key_store.create_ecdh_session(body.client_pub_key or "")
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=str(exc),
            ) from exc
    else:
        session = key_store.create_compat_session()

    policy = get_aes_policy_store().get_policy()
    return {
        **session,
        "enabled": policy.enabled,
        "enforce_required": policy.enforce_required,
        "whitelist_paths": list(policy.whitelist_paths),
        "encrypted_paths": list(policy.encrypted_paths),
    }


@router.get("/security/crypto-policy")
def api_security_crypto_policy() -> dict[str, Any]:
    """Return public AES-256-GCM transport encryption policy."""
    return get_aes_policy_store().get_policy().to_public_dict()


@router.get("/security/aes-whitelist")
def api_security_get_aes_whitelist(
    _auth: AuthContext = Depends(require_admin),
) -> dict[str, Any]:
    """Return full AES transport whitelist/encrypted policy (platform admin only)."""
    return get_aes_policy_store().get_policy().to_admin_dict()


@router.put("/security/aes-whitelist")
def api_security_update_aes_whitelist(
    body: AesWhitelistUpdateIn,
    db: Session = Depends(get_session),
    auth: AuthContext = Depends(require_admin),
) -> dict[str, Any]:
    """Validate and update AES transport policy at runtime (platform admin only)."""
    try:
        updated = get_aes_policy_store().update_policy(
            enabled=body.enabled,
            enforce_required=body.enforce_required,
            whitelist_paths=body.whitelist_paths,
            encrypted_paths=body.encrypted_paths,
        )
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=str(exc),
        ) from exc

    audit_svc.write_audit_auth(
        db,
        auth,
        action="security.aes_whitelist_update",
        resource_type="aes_policy",
        resource_id="global",
        detail=json.dumps(
            {
                "actor_id": auth.user_id or "",
                "actor_username": auth.username or "",
                "enabled": updated.enabled,
                "enforce_required": updated.enforce_required,
                "whitelist_count": len(updated.whitelist_paths),
                "encrypted_count": len(updated.encrypted_paths),
            },
            ensure_ascii=False,
        ),
    )
    return updated.to_admin_dict()
