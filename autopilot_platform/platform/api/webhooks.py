"""Per-project/org Webhook Subscriptions & Outbox Delivery inspection endpoints."""

from __future__ import annotations

import json
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, Field
from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from autopilot_platform.core.constants import API_V1_PREFIX
from autopilot_platform.core.webhook_security import validate_webhook_url

from ..auth import AuthContext, is_platform_admin, require_auth
from ..core.db import get_session
from ..core.models import (
    ProjectRow,
    WebhookDeliveryRow,
    WebhookSubscriptionRow,
    db_get,
    utcnow,
)
from ..ops.webhook_outbox import encrypt_webhook_secret, parse_subscription_events
from ..tenancy.organizations import (
    assert_can_access_org,
    assert_can_manage_org,
    member_org_ids,
)
from ..tenancy.projects import (
    assert_can_access_project,
    assert_can_write_project,
    visible_project_filter,
)

router = APIRouter(
    prefix=API_V1_PREFIX,
    tags=["webhooks"],
    dependencies=[Depends(require_auth)],
)


class WebhookSubscriptionCreateIn(BaseModel):
    name: str = Field(default="", max_length=128)
    org_id: str = Field(default="", max_length=128)
    project_id: str = Field(default="", max_length=128)
    url: str = Field(..., min_length=1, max_length=1024)
    secret: str = Field(default="", max_length=512)
    events: list[str] = Field(default_factory=lambda: ["*"])
    enabled: bool = True


def _serialize_subscription(row: WebhookSubscriptionRow) -> dict[str, Any]:
    return {
        "id": row.id,
        "name": row.name or "",
        "org_id": row.org_id or "",
        "project_id": row.project_id or "",
        "url": row.url or "",
        "has_secret": bool((row.secret_enc or "").strip()),
        "events": parse_subscription_events(row.events_json),
        "enabled": bool(row.enabled),
        "created_by": row.created_by or "",
        "created_at": row.created_at.isoformat() if row.created_at is not None else None,
    }


def _serialize_delivery(row: WebhookDeliveryRow) -> dict[str, Any]:
    return {
        "id": row.id,
        "subscription_id": row.subscription_id or "",
        "job_id": row.job_id or "",
        "event": row.event or "",
        "url": row.url or "",
        "status": row.status or "pending",
        "attempt_count": int(row.attempt_count or 0),
        "max_attempts": int(row.max_attempts or 5),
        "next_retry_at": (
            row.next_retry_at.isoformat() if row.next_retry_at is not None else None
        ),
        "last_status_code": row.last_status_code,
        "last_error": row.last_error or "",
        "created_at": row.created_at.isoformat() if row.created_at is not None else None,
        "delivered_at": (
            row.delivered_at.isoformat() if row.delivered_at is not None else None
        ),
    }


def _assert_can_write_scope(
    db: Session,
    auth: AuthContext,
    *,
    project_id: str,
    org_id: str,
) -> None:
    if is_platform_admin(auth):
        return
    if project_id:
        try:
            assert_can_write_project(db, auth, project_id)
        except PermissionError as exc:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)
            ) from exc
        return
    if org_id:
        try:
            assert_can_manage_org(db, auth, org_id)
        except PermissionError as exc:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)
            ) from exc
        return
    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail="全局 Webhook 订阅仅限平台管理员操作",
    )


def _assert_can_read_subscription(
    db: Session,
    auth: AuthContext,
    sub: WebhookSubscriptionRow,
) -> None:
    if is_platform_admin(auth):
        return
    if sub.project_id:
        try:
            assert_can_access_project(db, auth, sub.project_id)
        except PermissionError as exc:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)
            ) from exc
        return
    if sub.org_id:
        try:
            assert_can_access_org(db, auth, sub.org_id)
        except PermissionError as exc:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)
            ) from exc
        return
    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail="无权访问全局 Webhook 订阅",
    )


@router.post("/webhooks/subscriptions", status_code=status.HTTP_201_CREATED)
def api_create_webhook_subscription(
    body: WebhookSubscriptionCreateIn,
    db: Session = Depends(get_session),
    auth: AuthContext = Depends(require_auth),
) -> dict[str, Any]:
    clean_proj = (body.project_id or "").strip()
    clean_org = (body.org_id or "").strip()

    if clean_proj:
        proj = db_get(db, ProjectRow, clean_proj)
        if proj is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail="项目不存在"
            )
        proj_org = (getattr(proj, "org_id", None) or "").strip()
        if clean_org and proj_org and clean_org != proj_org:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="project_id 与 org_id 不匹配",
            )
        if not clean_org and proj_org:
            clean_org = proj_org

    _assert_can_write_scope(db, auth, project_id=clean_proj, org_id=clean_org)

    try:
        validated_url = validate_webhook_url(body.url, resolve=False)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)
        ) from exc
    if not validated_url:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="webhook url 不能为空"
        )

    events = [str(e).strip() for e in (body.events or []) if str(e or "").strip()]
    if not events:
        events = ["*"]

    secret_enc = encrypt_webhook_secret(body.secret) if (body.secret or "").strip() else ""
    row = WebhookSubscriptionRow(
        name=(body.name or "").strip(),
        org_id=clean_org,
        project_id=clean_proj,
        url=validated_url,
        secret_enc=secret_enc,
        events_json=json.dumps(events, ensure_ascii=False),
        enabled=bool(body.enabled),
        created_by=auth.username or auth.user_id or "",
        created_at=utcnow(),
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    return _serialize_subscription(row)


@router.get("/webhooks/subscriptions")
def api_list_webhook_subscriptions(
    project_id: str = Query(""),
    org_id: str = Query(""),
    db: Session = Depends(get_session),
    auth: AuthContext = Depends(require_auth),
) -> dict[str, Any]:
    clean_proj = (project_id or "").strip()
    clean_org = (org_id or "").strip()

    stmt = select(WebhookSubscriptionRow).order_by(
        WebhookSubscriptionRow.created_at.desc()
    )
    if clean_proj:
        if not is_platform_admin(auth):
            try:
                assert_can_access_project(db, auth, clean_proj)
            except PermissionError as exc:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)
                ) from exc
        stmt = stmt.where(WebhookSubscriptionRow.project_id == clean_proj)
    elif clean_org:
        if not is_platform_admin(auth):
            try:
                assert_can_access_org(db, auth, clean_org)
            except PermissionError as exc:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)
                ) from exc
            if auth.kind != "user":
                return {"items": [], "total": 0}
            vis_projs = visible_project_filter(db, auth)
            stmt = stmt.where(WebhookSubscriptionRow.org_id == clean_org)
            if vis_projs is not None:
                if vis_projs:
                    stmt = stmt.where(
                        or_(
                            WebhookSubscriptionRow.project_id == "",
                            WebhookSubscriptionRow.project_id.in_(vis_projs),
                        )
                    )
                else:
                    stmt = stmt.where(WebhookSubscriptionRow.project_id == "")
        else:
            stmt = stmt.where(WebhookSubscriptionRow.org_id == clean_org)
    elif not is_platform_admin(auth):
        if auth.kind != "user":
            return {"items": [], "total": 0}
        vis_projs = visible_project_filter(db, auth) or set()
        my_orgs = member_org_ids(db, auth.user_id)
        conds = []
        if vis_projs:
            conds.append(WebhookSubscriptionRow.project_id.in_(vis_projs))
        if my_orgs:
            conds.append(
                (WebhookSubscriptionRow.project_id == "")
                & WebhookSubscriptionRow.org_id.in_(my_orgs)
            )
        if not conds:
            return {"items": [], "total": 0}
        stmt = stmt.where(or_(*conds))

    rows = db.scalars(stmt).all()
    items = [_serialize_subscription(r) for r in rows]
    return {"items": items, "total": len(items)}


@router.delete("/webhooks/subscriptions/{sub_id}")
def api_delete_webhook_subscription(
    sub_id: str,
    db: Session = Depends(get_session),
    auth: AuthContext = Depends(require_auth),
) -> dict[str, Any]:
    row = db_get(db, WebhookSubscriptionRow, (sub_id or "").strip())
    if row is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Webhook 订阅不存在"
        )
    _assert_can_write_scope(
        db, auth, project_id=row.project_id or "", org_id=row.org_id or ""
    )
    db.delete(row)
    db.commit()
    return {"ok": True, "id": row.id}


@router.get("/webhooks/deliveries")
def api_list_webhook_deliveries(
    subscription_id: str = Query(""),
    job_id: str = Query(""),
    delivery_status: str = Query("", alias="status"),
    limit: int = Query(50, ge=1, le=200),
    db: Session = Depends(get_session),
    auth: AuthContext = Depends(require_auth),
) -> dict[str, Any]:
    clean_sub = (subscription_id or "").strip()
    clean_job = (job_id or "").strip()
    clean_status = (delivery_status or "").strip()

    stmt = select(WebhookDeliveryRow).order_by(WebhookDeliveryRow.created_at.desc())

    if clean_sub:
        sub = db_get(db, WebhookSubscriptionRow, clean_sub)
        if sub is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail="Webhook 订阅不存在"
            )
        _assert_can_read_subscription(db, auth, sub)
        stmt = stmt.where(WebhookDeliveryRow.subscription_id == clean_sub)
    elif not is_platform_admin(auth):
        if auth.kind != "user":
            return {"items": [], "total": 0}
        vis_projs = visible_project_filter(db, auth) or set()
        my_orgs = member_org_ids(db, auth.user_id)
        conds = []
        if vis_projs:
            conds.append(WebhookSubscriptionRow.project_id.in_(vis_projs))
        if my_orgs:
            conds.append(
                (WebhookSubscriptionRow.project_id == "")
                & WebhookSubscriptionRow.org_id.in_(my_orgs)
            )
        if not conds:
            return {"items": [], "total": 0}
        allowed_sub_ids = list(
            db.scalars(select(WebhookSubscriptionRow.id).where(or_(*conds))).all()
        )
        if not allowed_sub_ids:
            return {"items": [], "total": 0}
        stmt = stmt.where(WebhookDeliveryRow.subscription_id.in_(allowed_sub_ids))

    if clean_job:
        stmt = stmt.where(WebhookDeliveryRow.job_id == clean_job)
    if clean_status:
        stmt = stmt.where(WebhookDeliveryRow.status == clean_status)

    rows = db.scalars(stmt.limit(limit)).all()
    items = [_serialize_delivery(r) for r in rows]
    return {"items": items, "total": len(items)}
