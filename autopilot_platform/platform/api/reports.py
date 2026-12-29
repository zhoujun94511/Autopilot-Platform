"""Report analytics and per-case historical trend API."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, status as http_status
from sqlalchemy.orm import Session

from ..auth import AuthContext, require_auth
from ..core.db import get_session
from ..services.reports.case_trends import query_case_trends
from ..tenancy.projects import assert_can_access_project

router = APIRouter()


@router.get("/reports/case-trends")
def api_case_trends(
    project_id: str = Query(..., min_length=1, description="项目 ID"),
    days: int = Query(14, ge=1, le=365, description="统计时间窗口（天）"),
    limit: int = Query(50, ge=1, le=500, description="最多返回的用例条数"),
    db: Session = Depends(get_session),
    auth: AuthContext = Depends(require_auth),
) -> dict[str, Any]:
    """查询项目下单用例历史通过率、Flaky 率与 P50/P95 耗时趋势。"""
    pid = project_id.strip()
    try:
        assert_can_access_project(db, auth, pid)
    except PermissionError as exc:
        raise HTTPException(
            status_code=http_status.HTTP_403_FORBIDDEN, detail=str(exc)
        ) from exc
    items = query_case_trends(db, project_id=pid, days=days, limit=limit)
    return {
        "project_id": pid,
        "days": days,
        "limit": limit,
        "total": len(items),
        "items": items,
    }
