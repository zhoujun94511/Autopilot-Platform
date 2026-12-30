"""Scoped CI/CD Personal Access Tokens (PAT) service."""

from __future__ import annotations

import hashlib
import json
import secrets
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from ...core.models import ApiTokenRow, ProjectRow, UserRow, db_get, utcnow
from ...core.settings import pat_last_used_debounce_sec

PAT_PREFIX = "ap_pat_"
PAT_PREFIX_LEN = 14

VALID_PAT_SCOPES: frozenset[str] = frozenset(
    {
        "jobs:read",
        "jobs:write",
        "artifacts:read",
        "artifacts:write",
        "reports:read",
        "schedules:read",
        "schedules:write",
        "design:read",
        "design:write",
        "*",
    }
)


def as_utc(dt: datetime) -> datetime:
    """Normalize naive/aware datetimes to UTC for safe comparison across SQLite & Postgres."""
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def hash_pat(raw_token: str) -> str:
    return hashlib.sha256((raw_token or "").encode("utf-8")).hexdigest()


def parse_scopes(scopes_json: str | None) -> tuple[str, ...]:
    raw = (scopes_json or "").strip()
    if not raw:
        return ()
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError, json.JSONDecodeError):
        return ()
    if not isinstance(parsed, list):
        return ()
    out: list[str] = []
    for item in parsed:
        s = str(item or "").strip()
        if s and s not in out:
            out.append(s)
    return tuple(out)


def normalize_scopes(scopes: list[str] | tuple[str, ...] | None) -> list[str]:
    if not scopes:
        return ["*"]
    cleaned: list[str] = []
    for item in scopes:
        s = str(item or "").strip()
        if not s:
            continue
        if s not in VALID_PAT_SCOPES:
            raise ValueError(f"无效的 PAT scope: {s}")
        if s not in cleaned:
            cleaned.append(s)
    if not cleaned:
        raise ValueError("scopes 不能为空")
    return cleaned


def serialize_pat(row: ApiTokenRow, *, plaintext: str | None = None) -> dict[str, Any]:
    data: dict[str, Any] = {
        "id": row.id,
        "name": row.name or "",
        "token_prefix": row.token_prefix or "",
        "user_id": row.user_id,
        "org_id": row.org_id or "",
        "project_id": row.project_id or "",
        "scopes": list(parse_scopes(row.scopes_json)),
        "expires_at": row.expires_at.isoformat() if row.expires_at is not None else None,
        "last_used_at": row.last_used_at.isoformat() if row.last_used_at is not None else None,
        "revoked_at": row.revoked_at.isoformat() if row.revoked_at is not None else None,
        "created_at": row.created_at.isoformat() if row.created_at is not None else None,
    }
    if plaintext is not None:
        data["token"] = plaintext
    return data


def create_api_token(
    db: Session,
    *,
    user_id: str,
    name: str,
    scopes: list[str] | tuple[str, ...] | None = None,
    org_id: str = "",
    project_id: str = "",
    expires_in_days: int | None = None,
    expires_at: datetime | None = None,
) -> tuple[ApiTokenRow, str]:
    clean_name = (name or "").strip()
    if not clean_name:
        raise ValueError("令牌名称不能为空")
    if len(clean_name) > 128:
        raise ValueError("令牌名称长度不能超过 128")

    norm_scopes = normalize_scopes(scopes)
    clean_org = (org_id or "").strip()
    clean_proj = (project_id or "").strip()
    if clean_proj:
        proj = db_get(db, ProjectRow, clean_proj)
        if proj is None:
            raise LookupError("项目不存在")
        proj_org = (getattr(proj, "org_id", None) or "").strip()
        if clean_org and proj_org and clean_org != proj_org:
            raise ValueError("project_id 与 org_id 不匹配")
        if not clean_org and proj_org:
            clean_org = proj_org

    now = utcnow()
    resolved_expires: datetime | None = None
    if expires_at is not None:
        resolved_expires = as_utc(expires_at)
        if resolved_expires <= now:
            raise ValueError("expires_at 必须晚于当前时间")
    elif expires_in_days is not None:
        if expires_in_days < 1 or expires_in_days > 3650:
            raise ValueError("expires_in_days 必须在 1 到 3650 之间")
        resolved_expires = now + timedelta(days=int(expires_in_days))

    raw_token = f"{PAT_PREFIX}{secrets.token_urlsafe(32)}"
    row = ApiTokenRow(
        name=clean_name,
        token_prefix=raw_token[:PAT_PREFIX_LEN],
        token_hash=hash_pat(raw_token),
        user_id=user_id,
        org_id=clean_org,
        project_id=clean_proj,
        scopes_json=json.dumps(norm_scopes, ensure_ascii=False),
        expires_at=resolved_expires,
        created_at=now,
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    return row, raw_token


def list_user_api_tokens(db: Session, *, user_id: str) -> list[ApiTokenRow]:
    rows = db.scalars(
        select(ApiTokenRow)
        .where(ApiTokenRow.user_id == user_id)
        .order_by(ApiTokenRow.created_at.desc())
    ).all()
    return list(rows)


def revoke_api_token(
    db: Session,
    *,
    token_id: str,
    actor_user_id: str,
    is_admin: bool = False,
) -> ApiTokenRow:
    row = db_get(db, ApiTokenRow, (token_id or "").strip())
    if row is None:
        raise LookupError("令牌不存在")
    if not is_admin and row.user_id != actor_user_id:
        raise PermissionError("无权吊销他人令牌")
    if row.revoked_at is None:
        row.revoked_at = utcnow()
        db.commit()
        db.refresh(row)
    return row


def verify_pat_token(
    db: Session,
    raw_token: str,
    *,
    now: datetime | None = None,
) -> tuple[ApiTokenRow, UserRow, tuple[str, ...]] | None:
    """Validate an ``ap_pat_`` token; returns ``(token_row, user_row, scopes)`` or ``None``."""
    token = (raw_token or "").strip()
    if not token.startswith(PAT_PREFIX):
        return None
    token_hash = hash_pat(token)
    row = db.scalars(
        select(ApiTokenRow).where(ApiTokenRow.token_hash == token_hash)
    ).first()
    if row is None:
        return None
    if row.revoked_at is not None:
        return None
    current = as_utc(now) if now is not None else utcnow()
    if row.expires_at is not None and as_utc(row.expires_at) <= current:
        return None
    user = db_get(db, UserRow, row.user_id)
    if user is None or bool(user.disabled):
        return None
    debounce_sec = pat_last_used_debounce_sec()
    should_update_last_used = (
        row.last_used_at is None
        or debounce_sec <= 0
        or (current - as_utc(row.last_used_at)).total_seconds() >= debounce_sec
    )
    if should_update_last_used:
        row.last_used_at = current
        db.commit()
    return row, user, parse_scopes(row.scopes_json)


def required_scope_for_request(method: str, path: str) -> str | None:
    """Map API path + HTTP method to a PAT scope; unmapped routes return None (default-deny)."""
    m = (method or "GET").upper()
    p = (path or "").strip()
    if p.startswith("/api/v1/"):
        p = p[len("/api/v1") :]
    elif p == "/api/v1":
        p = "/"
    is_read = m in ("GET", "HEAD", "OPTIONS")
    if p == "/jobs" or p.startswith("/jobs/"):
        return "jobs:read" if is_read else "jobs:write"
    if p == "/artifacts" or p.startswith("/artifacts/"):
        return "artifacts:read" if is_read else "artifacts:write"
    if p == "/reports" or p.startswith("/reports/"):
        return "reports:read" if is_read else "jobs:write"
    if p == "/schedules" or p.startswith("/schedules/"):
        return "schedules:read" if is_read else "schedules:write"
    if p == "/design" or p.startswith("/design/"):
        return "design:read" if is_read else "design:write"
    return None


def scope_allows(granted_scopes: tuple[str, ...], required_scope: str) -> bool:
    if not required_scope:
        return True
    if "*" in granted_scopes:
        return True
    if required_scope in granted_scopes:
        return True
    # Write scope implies read scope for the same domain
    if required_scope.endswith(":read"):
        write_equiv = required_scope[: -len(":read")] + ":write"
        if write_equiv in granted_scopes:
            return True
    return False
