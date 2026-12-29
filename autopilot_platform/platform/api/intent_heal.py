"""Self-healing locator proposal & approval endpoints."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from autopilot_platform.core.constants import API_V1_PREFIX

from ..auth import AuthContext, is_platform_admin, require_auth
from ..core.db import get_session
from ..core.models import ProjectRow, db_get
from ..ops import audit as audit_svc
from ..services.intent.heal_approval import (
    HealDecision,
    VALID_HEAL_STATUSES,
    get_heal_proposal,
    list_heal_proposals,
    review_heal_proposal,
    submit_heal_proposal,
)
from ..tenancy.projects import (
    assert_can_access_project,
    assert_can_write_project,
    visible_project_filter,
)

router = APIRouter(
    prefix=API_V1_PREFIX,
    tags=["intent-heal"],
    dependencies=[Depends(require_auth)],
)


class HealProposalCreateIn(BaseModel):
    project_id: str = Field(..., min_length=1, max_length=128)
    case_name: str = Field(..., min_length=1, max_length=256)
    intent_id: str = Field(default="", max_length=128)
    old_locator: str = Field(..., min_length=1, max_length=2048)
    new_locator: str = Field(..., min_length=1, max_length=2048)
    confidence: float = Field(default=0.0, ge=0.0, le=1.0)
    job_id: str = Field(default="", max_length=128)


class HealProposalReviewIn(BaseModel):
    note: str = Field(default="", max_length=1024)


def _assert_project_write(db: Session, auth: AuthContext, project_id: str) -> None:
    if is_platform_admin(auth):
        return
    try:
        assert_can_write_project(db, auth, project_id)
    except PermissionError as exc:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)
        ) from exc


def _assert_project_read(db: Session, auth: AuthContext, project_id: str) -> None:
    if is_platform_admin(auth):
        return
    try:
        assert_can_access_project(db, auth, project_id)
    except PermissionError as exc:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)
        ) from exc


@router.post("/intent/heals", status_code=status.HTTP_201_CREATED)
def api_submit_heal_proposal(
    body: HealProposalCreateIn,
    db: Session = Depends(get_session),
    auth: AuthContext = Depends(require_auth),
) -> dict[str, Any]:
    clean_proj = (body.project_id or "").strip()
    _assert_project_write(db, auth, clean_proj)
    if db_get(db, ProjectRow, clean_proj) is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="项目不存在"
        )
    try:
        return submit_heal_proposal(
            project_id=clean_proj,
            case_name=body.case_name,
            intent_id=body.intent_id,
            old_locator=body.old_locator,
            new_locator=body.new_locator,
            confidence=body.confidence,
            job_id=body.job_id,
            submitted_by=auth.username or auth.user_id or "",
        )
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)
        ) from exc


@router.get("/intent/heals")
def api_list_heal_proposals(
    project_id: str = Query(""),
    proposal_status: str = Query("", alias="status"),
    db: Session = Depends(get_session),
    auth: AuthContext = Depends(require_auth),
) -> dict[str, Any]:
    clean_proj = (project_id or "").strip()
    clean_status = (proposal_status or "").strip().lower()
    if clean_status and clean_status not in VALID_HEAL_STATUSES:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"无效的状态过滤值: {clean_status}",
        )

    if clean_proj:
        _assert_project_read(db, auth, clean_proj)
        items = list_heal_proposals(project_id=clean_proj, status=clean_status)
        return {"items": items, "total": len(items)}

    all_items = list_heal_proposals(status=clean_status)
    if is_platform_admin(auth):
        return {"items": all_items, "total": len(all_items)}

    visible = visible_project_filter(db, auth)
    if visible is None:
        return {"items": all_items, "total": len(all_items)}
    filtered = [
        item for item in all_items if str(item.get("project_id") or "") in visible
    ]
    return {"items": filtered, "total": len(filtered)}


def _handle_review(
    heal_id: str,
    decision: HealDecision,
    body: HealProposalReviewIn | None,
    db: Session,
    auth: AuthContext,
) -> dict[str, Any]:
    existing = get_heal_proposal(heal_id)
    if existing is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="自愈提案不存在"
        )
    proj_id = str(existing.get("project_id") or "")
    _assert_project_write(db, auth, proj_id)

    note = (body.note if body is not None else "").strip()
    reviewer = auth.username or auth.user_id or ""
    try:
        updated = review_heal_proposal(
            heal_id,
            decision=decision,
            reviewer=reviewer,
            note=note,
        )
    except LookupError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)
        ) from exc
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail=str(exc)
        ) from exc

    action = "intent_heal.approve" if decision == "approved" else "intent_heal.reject"
    detail = f"{updated.get('case_name', '')}:{decision}"
    if note:
        detail = f"{detail} ({note})"
    audit_svc.write_audit_auth(
        db,
        auth,
        action=action,
        resource_type="intent_heal",
        resource_id=str(updated.get("id") or heal_id),
        project_id=proj_id,
        detail=detail,
    )
    return updated


@router.post("/intent/heals/{heal_id}/approve")
def api_approve_heal_proposal(
    heal_id: str,
    body: HealProposalReviewIn | None = None,
    db: Session = Depends(get_session),
    auth: AuthContext = Depends(require_auth),
) -> dict[str, Any]:
    return _handle_review(heal_id, "approved", body, db, auth)


@router.post("/intent/heals/{heal_id}/reject")
def api_reject_heal_proposal(
    heal_id: str,
    body: HealProposalReviewIn | None = None,
    db: Session = Depends(get_session),
    auth: AuthContext = Depends(require_auth),
) -> dict[str, Any]:
    return _handle_review(heal_id, "rejected", body, db, auth)
