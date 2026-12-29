"""轻量 Prometheus 文本指标（无 prometheus_client 依赖）。"""

from __future__ import annotations

import re
import threading
from collections import defaultdict
from typing import Iterable

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from autopilot_platform.core.constants import JobStatus
from ..ai import ai_usage

_lock = threading.Lock()
_counters: dict[tuple[str, tuple[tuple[str, str], ...]], float] = defaultdict(float)

_HTTP_DURATION_BUCKETS: tuple[float, ...] = (
    0.01,
    0.05,
    0.1,
    0.25,
    0.5,
    1.0,
    2.5,
    5.0,
    10.0,
)
_HTTP_HIST_MAX_SERIES = 2000
_UUID_SEG_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)
_HEX_ID_SEG_RE = re.compile(r"^[0-9a-fA-F]{8,}$")
_NUMERIC_ID_SEG_RE = re.compile(r"^\d+$")
# key=(method, norm_path) -> [bucket_counts..., inf_count, sum_seconds, total_count]
_http_histograms: dict[tuple[str, str], list[float]] = {}


def _key(name: str, labels: dict[str, str] | None = None) -> tuple[str, tuple[tuple[str, str], ...]]:
    items = tuple(sorted((labels or {}).items()))
    return name, items


def inc(name: str, *, labels: dict[str, str] | None = None, amount: float = 1.0) -> None:
    with _lock:
        _counters[_key(name, labels)] += amount


def reset_for_tests() -> None:
    with _lock:
        _counters.clear()
        _http_histograms.clear()


def normalize_http_path(path: str) -> str:
    """将路径中的 UUID / 十六进制 ID / 纯数字段归并为 ``:id``，控制指标基数。"""
    clean = (path or "/").split("?", 1)[0].strip()
    if not clean or clean == "/":
        return "/"
    parts: list[str] = []
    for seg in clean.split("/"):
        if not seg:
            continue
        if (
            _UUID_SEG_RE.match(seg)
            or _HEX_ID_SEG_RE.match(seg)
            or _NUMERIC_ID_SEG_RE.match(seg)
        ):
            parts.append(":id")
        else:
            parts.append(seg)
    return "/" + "/".join(parts)


def observe_http_request(
    method: str,
    path: str,
    status_code: int,
    duration_s: float,
) -> None:
    """线程安全记录 HTTP RED 指标（请求计数与耗时直方图）。"""
    m = (method or "UNKNOWN").strip().upper() or "UNKNOWN"
    norm_path = normalize_http_path(path)
    code = int(status_code)
    status_class = f"{code // 100}xx" if 100 <= code <= 599 else "other"
    dur = max(0.0, float(duration_s))

    bucket_len = len(_HTTP_DURATION_BUCKETS)
    with _lock:
        hist_key = (m, norm_path)
        if hist_key not in _http_histograms and len(_http_histograms) >= _HTTP_HIST_MAX_SERIES:
            norm_path = "/:other"
            hist_key = (m, norm_path)
        _counters[
            _key(
                "mc_http_requests_total",
                {"method": m, "path": norm_path, "status_class": status_class},
            )
        ] += 1.0
        state = _http_histograms.get(hist_key)
        if state is None:
            # [b0, b1, ..., bN-1, +Inf, sum, count]
            state = [0.0] * (bucket_len + 3)
            _http_histograms[hist_key] = state
        for idx, bound in enumerate(_HTTP_DURATION_BUCKETS):
            if dur <= bound:
                state[idx] += 1.0
        state[bucket_len] += 1.0  # +Inf
        state[bucket_len + 1] += dur  # sum
        state[bucket_len + 2] += 1.0  # count


def inc_db_slow_query() -> None:
    """慢查询计数加一。"""
    inc("mc_db_slow_queries_total")


def note_job_terminal(status: str) -> None:
    """任务进入终态时累加计数。"""
    inc("mc_job_terminal_total", labels={"status": status})


def note_stale_reclaimed(n: int) -> None:
    if n > 0:
        inc("mc_stale_reclaimed_total", amount=float(n))


def note_alert_sent(event: str, *, ok: bool) -> None:
    inc("mc_alert_sent_total", labels={"event": event, "ok": "1" if ok else "0"})


def _escape_label(v: str) -> str:
    return v.replace("\\", "\\\\").replace("\n", "\\n").replace('"', '\\"')


def _format_labels(labels: Iterable[tuple[str, str]]) -> str:
    parts = [f'{k}="{_escape_label(v)}"' for k, v in labels]
    return "{" + ",".join(parts) + "}" if parts else ""


def _gauge_lines(name: str, help_text: str, samples: list[tuple[dict[str, str], float]]) -> list[str]:
    lines = [f"# HELP {name} {help_text}", f"# TYPE {name} gauge"]
    for labels, val in samples:
        lines.append(f"{name}{_format_labels(sorted(labels.items()))} {val}")
    return lines


def _counter_lines_from_store(name: str, help_text: str) -> list[str]:
    lines = [f"# HELP {name} {help_text}", f"# TYPE {name} counter"]
    with _lock:
        items = [(labs, v) for (n, labs), v in _counters.items() if n == name]
    if not items:
        lines.append(f"{name} 0")
        return lines
    for labs, v in sorted(items, key=lambda x: x[0]):
        lines.append(f"{name}{_format_labels(labs)} {v}")
    return lines


def _http_histogram_lines() -> list[str]:
    name = "mc_http_request_duration_seconds"
    lines = [
        f"# HELP {name} HTTP request duration in seconds",
        f"# TYPE {name} histogram",
    ]
    with _lock:
        snapshot = [(k, list(v)) for k, v in _http_histograms.items()]
    bucket_len = len(_HTTP_DURATION_BUCKETS)
    for (method, path), state in sorted(snapshot, key=lambda x: x[0]):
        base_labels = [("method", method), ("path", path)]
        for idx, bound in enumerate(_HTTP_DURATION_BUCKETS):
            labs = sorted([*base_labels, ("le", str(bound))])
            lines.append(f"{name}_bucket{_format_labels(labs)} {int(state[idx])}")
        inf_labs = sorted([*base_labels, ("le", "+Inf")])
        lines.append(f"{name}_bucket{_format_labels(inf_labs)} {int(state[bucket_len])}")
        lines.append(f"{name}_sum{_format_labels(base_labels)} {state[bucket_len + 1]:.6f}")
        lines.append(f"{name}_count{_format_labels(base_labels)} {int(state[bucket_len + 2])}")
    return lines


def _db_pool_gauge_lines(db: Session) -> list[str]:
    try:
        bind = db.get_bind()
    except Exception:  # noqa: BLE001
        bind = getattr(db, "bind", None)
    pool = getattr(bind, "pool", None) if bind is not None else None
    if pool is None:
        return []
    out: list[str] = []
    specs = (
        ("mc_db_pool_size", "SQLAlchemy connection pool configured size", "size"),
        (
            "mc_db_pool_checkedout",
            "SQLAlchemy connection pool checked-out connections",
            "checkedout",
        ),
        (
            "mc_db_pool_overflow",
            "SQLAlchemy connection pool overflow connections",
            "overflow",
        ),
    )
    for metric_name, help_text, method_name in specs:
        fn = getattr(pool, method_name, None)
        if not callable(fn):
            continue
        try:
            raw_val = fn()
            if not isinstance(raw_val, (int, float)):
                continue
            val = float(raw_val)
        except Exception:  # noqa: BLE001
            continue
        out.extend(_gauge_lines(metric_name, help_text, [({}, val)]))
    return out


def _remote_ws_gauge_lines() -> list[str]:
    sessions = 0
    peers = 0
    try:
        from ..services.remote.hub import get_remote_socket_hub

        hub = get_remote_socket_hub()
        guard = getattr(hub, "_guard", None)
        sessions_map = getattr(hub, "_sessions", None)
        if isinstance(sessions_map, dict):
            if guard is not None:
                with guard:
                    sessions = len(sessions_map)
                    peers = sum(len(p) for p in sessions_map.values())
            else:
                sessions = len(sessions_map)
                peers = sum(len(p) for p in sessions_map.values())
    except Exception:  # noqa: BLE001
        pass
    out: list[str] = []
    out.extend(
        _gauge_lines(
            "mc_remote_ws_sessions",
            "Active remote device WebSocket sessions",
            [({}, float(sessions))],
        )
    )
    out.extend(
        _gauge_lines(
            "mc_remote_ws_peers",
            "Active remote device WebSocket peers",
            [({}, float(peers))],
        )
    )
    return out


def collect_text(db: Session | None = None) -> str:
    """生成 Prometheus exposition 文本。"""
    from .models import DeviceRow, JobRow, RunnerRow, utcnow
    from ..services.shared.status import is_online

    lines: list[str] = []
    lines.extend(
        _counter_lines_from_store(
            "mc_http_requests_total",
            "HTTP requests total by method, normalized path, and status class",
        )
    )
    lines.extend(_http_histogram_lines())
    lines.extend(
        _counter_lines_from_store(
            "mc_db_slow_queries_total",
            "Database queries exceeding slow-query threshold since process start",
        )
    )
    lines.extend(
        _counter_lines_from_store(
            "mc_job_terminal_total",
            "Job terminal status events since process start",
        )
    )
    lines.extend(
        _counter_lines_from_store(
            "mc_stale_reclaimed_total",
            "Jobs reclaimed as stale since process start",
        )
    )
    lines.extend(
        _counter_lines_from_store(
            "mc_alert_sent_total",
            "Ops alert webhook attempts since process start",
        )
    )
    lines.extend(
        _counter_lines_from_store(
            "mc_ai_chat_calls_total",
            "AI chat completion calls since process start",
        )
    )
    lines.extend(
        _counter_lines_from_store(
            "mc_ai_tokens_total",
            "AI token totals reported by providers since process start",
        )
    )

    if db is not None:
        status_counts: dict[str, int] = {s.value: 0 for s in JobStatus}
        for status, cnt in db.execute(
            select(JobRow.status, func.count()).group_by(JobRow.status)
        ).all():
            status_counts[str(status)] = int(cnt)
        lines.extend(
            _gauge_lines(
                "mc_jobs",
                "Current jobs by status",
                [({"status": st}, float(n)) for st, n in sorted(status_counts.items())],
            )
        )

        oldest_pending = db.scalar(
            select(func.min(JobRow.created_at)).where(
                JobRow.status == JobStatus.PENDING.value
            )
        )
        lag_s = 0.0
        if oldest_pending is not None:
            now = utcnow()
            if oldest_pending.tzinfo is not None and now.tzinfo is None:
                oldest_pending = oldest_pending.replace(tzinfo=None)
            elif oldest_pending.tzinfo is None and now.tzinfo is not None:
                now = now.replace(tzinfo=None)
            lag_s = max(0.0, (now - oldest_pending).total_seconds())
        lines.extend(
            _gauge_lines(
                "mc_job_queue_oldest_pending_seconds",
                "Age in seconds of the oldest pending job",
                [({}, round(lag_s, 3))],
            )
        )

        lines.extend(_db_pool_gauge_lines(db))

        runners = list(db.scalars(select(RunnerRow)).all())
        online_n = sum(1 for r in runners if is_online(r.last_heartbeat_at))
        lines.extend(
            _gauge_lines(
                "mc_runners",
                "Registered runners",
                [
                    ({"state": "online"}, float(online_n)),
                    ({"state": "total"}, float(len(runners))),
                ],
            )
        )

        devices = list(db.scalars(select(DeviceRow)).all())
        free_n = sum(1 for d in devices if not (d.busy_job_id or "").strip())
        lines.extend(
            _gauge_lines(
                "mc_devices",
                "TR pool devices",
                [
                    ({"state": "total"}, float(len(devices))),
                    ({"state": "free"}, float(free_n)),
                    ({"state": "busy"}, float(len(devices) - free_n)),
                ],
            )
        )

    lines.extend(_remote_ws_gauge_lines())

    lines.append("")
    return "\n".join(lines)


render_prometheus = collect_text


def ops_summary(db: Session) -> dict:
    """管理台运维摘要（JSON）。"""
    from .models import DeviceRow, JobRow, RunnerRow
    from ..services.shared.status import is_online

    jobs_by_status: dict[str, int] = {s.value: 0 for s in JobStatus}
    for status, cnt in db.execute(
        select(JobRow.status, func.count()).group_by(JobRow.status)
    ).all():
        jobs_by_status[str(status)] = int(cnt)

    runners = list(db.scalars(select(RunnerRow)).all())
    online_ids = {
        r.runner_id for r in runners if is_online(r.last_heartbeat_at)
    }
    runners_online = len(online_ids)
    runners_registered = len(runners)
    devices = list(db.scalars(select(DeviceRow)).all())
    online_devices = [d for d in devices if d.runner_id in online_ids]
    with _lock:
        counters = {
            f"{n}" + (";" + ",".join(f"{k}={v}" for k, v in labs) if labs else ""): val
            for (n, labs), val in _counters.items()
        }

    return {
        "jobs_by_status": jobs_by_status,
        "runners_online": runners_online,
        "runners_offline": max(0, runners_registered - runners_online),
        "runners_total": runners_registered,
        "devices_total": len(online_devices),
        "devices_busy": sum(
            1 for d in online_devices if (d.busy_job_id or "").strip()
        ),
        "counters": counters,
        "metrics_path": "/metrics",
        "ai": _ops_ai_snapshot(db),
    }


def _ops_ai_snapshot(db: Session) -> dict:
    """O6/T7：运维摘要中的 AI 用量与降级占比。"""
    out: dict = {}
    try:
        out["tokens"] = ai_usage.usage_summary(top_projects=5)
    except Exception as exc:  # noqa: BLE001
        out["tokens"] = {"error": str(exc)[:200]}
    try:
        from ..services.design.stats import degraded_case_stats

        out["degraded"] = degraded_case_stats(db, None)
    except Exception as exc:  # noqa: BLE001
        out["degraded"] = {"error": str(exc)[:200]}
    return out
