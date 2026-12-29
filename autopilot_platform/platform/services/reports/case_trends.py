"""规范化用例执行历史入库与单用例趋势查询。"""

from __future__ import annotations

import math
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from ...core.models import CaseRunRow, JobRow, new_id, utcnow


def _safe_nonneg_int(val: Any) -> int:
    try:
        return max(0, int(val or 0))
    except (TypeError, ValueError):
        return 0


def _norm_case_status(raw: Any) -> str:
    s = str(raw or "").strip().lower()
    if s in ("pass", "passed", "ok", "success", "succeeded"):
        return "PASS"
    if s in ("fail", "failed", "error", "broken"):
        return "FAIL"
    if s in ("cancel", "cancelled", "canceled"):
        return "CANCEL"
    if s in ("skip", "skipped"):
        return "SKIP"
    return (s.upper() or "PASS")[:32]


def _parse_run_timestamp(payload: dict[str, Any], job: JobRow) -> datetime:
    raw_ts = payload.get("finished_at") if isinstance(payload, dict) else None
    if isinstance(raw_ts, str) and raw_ts.strip():
        try:
            dt = datetime.fromisoformat(raw_ts.strip().replace("Z", "+00:00"))
            if dt.tzinfo is None:
                return dt.replace(tzinfo=timezone.utc)
            return dt.astimezone(timezone.utc)
        except ValueError:
            pass
    fallback = job.updated_at or job.created_at or utcnow()
    if fallback.tzinfo is None:
        return fallback.replace(tzinfo=timezone.utc)
    return fallback.astimezone(timezone.utc)


def _percentile_ms(sorted_vals: list[int], q: float) -> int:
    if not sorted_vals:
        return 0
    n = len(sorted_vals)
    if n == 1:
        return sorted_vals[0]
    pos = (n - 1) * q
    lo = int(math.floor(pos))
    hi = int(math.ceil(pos))
    if lo == hi:
        return sorted_vals[lo]
    frac = pos - lo
    return int(round(sorted_vals[lo] + (sorted_vals[hi] - sorted_vals[lo]) * frac))


def sync_case_runs(db: Session, job: JobRow, payload: dict[str, Any]) -> int:
    """幂等替换 ``job.id`` 对应的 ``CaseRunRow`` 规范化历史记录，返回写入条数。"""
    db.execute(delete(CaseRunRow).where(CaseRunRow.job_id == job.id))
    cases = payload.get("cases") if isinstance(payload, dict) else None
    if not isinstance(cases, list) or not cases:
        db.flush()
        return 0

    project_id = str(job.project_id or payload.get("project_id") or "").strip()[:128]
    run_ts = _parse_run_timestamp(payload, job)
    inserted = 0

    for item in cases:
        if not isinstance(item, dict):
            continue
        case_name = str(item.get("name") or item.get("case_name") or "").strip()[:256]
        case_id = str(
            item.get("case_id")
            or item.get("logical_case_id")
            or item.get("case_key")
            or ""
        ).strip()[:128]
        status = _norm_case_status(item.get("status"))
        flaky = bool(item.get("flaky", False))
        retry_count = _safe_nonneg_int(item.get("retry_count", 0))
        duration_ms = _safe_nonneg_int(item.get("duration_ms", 0))
        fail_class = str(item.get("fail_class") or "").strip()[:64]
        error_message = str(
            item.get("error_message") or item.get("error") or ""
        ).strip()[:2000]

        db.add(
            CaseRunRow(
                id=new_id(),
                job_id=job.id,
                project_id=project_id,
                case_name=case_name,
                case_id=case_id,
                status=status,
                flaky=flaky,
                retry_count=retry_count,
                duration_ms=duration_ms,
                fail_class=fail_class,
                error_message=error_message,
                created_at=run_ts,
            )
        )
        inserted += 1

    db.flush()
    return inserted


def query_case_trends(
    db: Session,
    *,
    project_id: str,
    days: int = 14,
    limit: int = 50,
) -> list[dict[str, Any]]:
    """按 ``(case_name, case_id)`` 聚合项目在时间窗口内的历史通过率、Flaky 率与 P50/P95 耗时。"""
    pid = (project_id or "").strip()
    if not pid:
        return []
    window_days = max(1, min(int(days or 14), 365))
    cap = max(1, min(int(limit or 50), 500))
    cutoff = utcnow() - timedelta(days=window_days)

    rows = list(
        db.scalars(
            select(CaseRunRow)
            .where(CaseRunRow.project_id == pid, CaseRunRow.created_at >= cutoff)
            .order_by(CaseRunRow.created_at.asc(), CaseRunRow.id.asc())
        ).all()
    )
    if not rows:
        return []

    grouped: dict[tuple[str, str], list[CaseRunRow]] = {}
    for row in rows:
        key = (row.case_name or "", row.case_id or "")
        grouped.setdefault(key, []).append(row)

    trends: list[dict[str, Any]] = []
    for (case_name, case_id), group in grouped.items():
        total_runs = len(group)
        passed = sum(1 for r in group if (r.status or "").upper() == "PASS")
        failed = sum(1 for r in group if (r.status or "").upper() == "FAIL")
        flaky_runs = sum(1 for r in group if bool(r.flaky))
        durations = sorted(_safe_nonneg_int(r.duration_ms) for r in group)
        last_row = group[-1]
        last_ts = last_row.created_at
        if last_ts is not None and last_ts.tzinfo is None:
            last_ts = last_ts.replace(tzinfo=timezone.utc)
        trends.append(
            {
                "case_name": case_name,
                "case_id": case_id,
                "total_runs": total_runs,
                "passed": passed,
                "failed": failed,
                "flaky_runs": flaky_runs,
                "pass_rate": round(passed / total_runs, 4) if total_runs else 0.0,
                "flaky_rate": round(flaky_runs / total_runs, 4) if total_runs else 0.0,
                "p50_duration_ms": _percentile_ms(durations, 0.50),
                "p95_duration_ms": _percentile_ms(durations, 0.95),
                "last_status": str(last_row.status or ""),
                "last_run_at": last_ts.isoformat() if last_ts is not None else "",
            }
        )

    trends.sort(
        key=lambda x: (
            -int(x["failed"]),
            -int(x["flaky_runs"]),
            -int(x["total_runs"]),
            str(x["case_name"]),
            str(x["case_id"]),
        )
    )
    return trends[:cap]
