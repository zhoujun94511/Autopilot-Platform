"""Scoped CI/CD Personal Access Token (PAT) API endpoints."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from autopilot_platform.core.constants import API_V1_PREFIX

from ..auth import AuthContext, is_platform_admin, require_auth
from ..core.db import get_session
from ..services.identity.api_tokens import (
    create_api_token,
    list_user_api_tokens,
    revoke_api_token,
    serialize_pat,
)
from ..tenancy.organizations import assert_can_access_org
from ..tenancy.projects import assert_can_access_project

router = APIRouter(
    prefix=API_V1_PREFIX,
    tags=["tokens"],
    dependencies=[Depends(require_auth)],
)


class PatCreateIn(BaseModel):
    name: str = Field(..., min_length=1, max_length=128)
    scopes: list[str] = Field(default_factory=lambda: ["*"])
    org_id: str = Field(default="", max_length=128)
    project_id: str = Field(default="", max_length=128)
    expires_in_days: int | None = Field(default=None, ge=1, le=3650)
    expires_at: datetime | None = None


@router.post("/tokens", status_code=status.HTTP_201_CREATED)
def api_create_pat(
    body: PatCreateIn,
    db: Session = Depends(get_session),
    auth: AuthContext = Depends(require_auth),
) -> dict[str, Any]:
    if auth.kind != "user" or not (auth.user_id or "").strip():
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="仅登录用户可签发个人访问令牌",
        )

    clean_org = (body.org_id or "").strip()
    clean_proj = (body.project_id or "").strip()

    if not is_platform_admin(auth):
        if clean_org:
            try:
                assert_can_access_org(db, auth, clean_org)
            except PermissionError as exc:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)
                ) from exc
        if clean_proj:
            try:
                assert_can_access_project(db, auth, clean_proj)
            except PermissionError as exc:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)
                ) from exc

    try:
        row, plaintext = create_api_token(
            db,
            user_id=auth.user_id,
            name=body.name,
            scopes=body.scopes,
            org_id=clean_org,
            project_id=clean_proj,
            expires_in_days=body.expires_in_days,
            expires_at=body.expires_at,
        )
    except LookupError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc

    return serialize_pat(row, plaintext=plaintext)


@router.get("/tokens")
def api_list_pats(
    db: Session = Depends(get_session),
    auth: AuthContext = Depends(require_auth),
) -> dict[str, Any]:
    if auth.kind != "user" or not (auth.user_id or "").strip():
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="仅登录用户可查看个人访问令牌",
        )
    rows = list_user_api_tokens(db, user_id=auth.user_id)
    items = [serialize_pat(r) for r in rows]
    return {"items": items, "total": len(items)}


@router.delete("/tokens/{token_id}")
def api_revoke_pat(
    token_id: str,
    db: Session = Depends(get_session),
    auth: AuthContext = Depends(require_auth),
) -> dict[str, Any]:
    if auth.kind != "user" and not is_platform_admin(auth):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="无权吊销个人访问令牌",
        )
    try:
        row = revoke_api_token(
            db,
            token_id=token_id,
            actor_user_id=auth.user_id,
            is_admin=is_platform_admin(auth),
        )
    except LookupError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except PermissionError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc
    return {
        "ok": True,
        "id": row.id,
        "revoked_at": row.revoked_at.isoformat() if row.revoked_at is not None else None,
    }
