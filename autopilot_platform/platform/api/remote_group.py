"""Multi-device group control broadcast and remote session audit replay API."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from autopilot_platform.core.constants import API_V1_PREFIX

from ..auth import AuthContext, require_auth
from ..core.db import get_session
from ..services.remote.group_control import broadcast_group_input
from ..services.remote.session_audit import list_remote_actions
from ..services.remote.sessions import get_remote_session

router = APIRouter(
    prefix=API_V1_PREFIX,
    tags=["remote-group"],
    dependencies=[Depends(require_auth)],
)


class GroupRemoteInputIn(BaseModel):
    session_ids: list[str] = Field(..., min_length=1, max_length=100)
    action: str = Field(..., min_length=1, max_length=64)
    params: dict[str, Any] = Field(default_factory=dict)
    sensitive: bool = False


@router.post("/remote/group/input")
def api_broadcast_group_input(
    body: GroupRemoteInputIn,
    db: Session = Depends(get_session),
    auth: AuthContext = Depends(require_auth),
) -> dict[str, Any]:
    try:
        return broadcast_group_input(
            db,
            session_ids=body.session_ids,
            action=body.action,
            params=body.params,
            auth=auth,
            sensitive=body.sensitive,
        )
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)
        ) from exc
    except PermissionError as exc:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)
        ) from exc


@router.get("/remote/sessions/{session_id}/audit-events")
def api_list_remote_audit_events(
    session_id: str,
    limit: int = Query(500, ge=1, le=1000),
    db: Session = Depends(get_session),
    auth: AuthContext = Depends(require_auth),
) -> dict[str, Any]:
    try:
        get_remote_session(db, session_id, auth)
        items = list_remote_actions(session_id, limit=limit)
    except LookupError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)
        ) from exc
    except PermissionError as exc:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)
        ) from exc
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)
        ) from exc
    return {
        "session_id": session_id,
        "items": items,
        "total": len(items),
    }
