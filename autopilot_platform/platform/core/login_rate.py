"""登录失败限速（防暴力破解）。

默认写入共享库表 ``login_rate_buckets``，多 worker / 多实例共库时生效（AUD-P2-005）。
无 Session 时回退进程内字典（仅单测 / 无 DB 场景）。
"""

from __future__ import annotations

import json
import threading
import time
from collections import defaultdict
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from sqlalchemy.orm import Session

_lock = threading.Lock()
# key -> 失败时间戳列表（仅 memory 回退）
_failures: dict[str, list[float]] = defaultdict(list)

# 窗口内最多失败次数；超限返回 429
WINDOW_SEC = 60.0
MAX_FAILURES = 8
MAX_USER_FAILURES = 20
LOCKOUT_SEC = 60.0
_PRUNE_INTERVAL_SEC = 60.0
_last_db_prune: float = 0.0


def _secondary_user_key(key: str) -> str:
    k = (key or "").strip()
    if not k or k.startswith("user|") or "|" not in k:
        return ""
    uname = k.split("|", 1)[1].strip().lower()
    return f"user|{uname}" if uname else ""


def _prune_times(times: list[float], now: float) -> list[float]:
    cutoff = now - WINDOW_SEC
    return [t for t in times if t >= cutoff]


def _prune(key: str, now: float) -> None:
    pruned = _prune_times(_failures.get(key, []), now)
    if pruned:
        _failures[key] = pruned
    else:
        _failures.pop(key, None)


def _maybe_prune_expired_db_rows(db: Session, now: float) -> None:
    global _last_db_prune
    if now - _last_db_prune < _PRUNE_INTERVAL_SEC:
        return
    _last_db_prune = now
    from datetime import timedelta
    from sqlalchemy import delete

    from .models import LoginRateRow, utcnow

    cutoff = utcnow() - timedelta(seconds=max(WINDOW_SEC, LOCKOUT_SEC) * 2)
    try:
        db.execute(delete(LoginRateRow).where(LoginRateRow.updated_at < cutoff))
        db.commit()
    except Exception:  # noqa: BLE001
        db.rollback()


def _is_postgres(db: Session) -> bool:
    try:
        return db.get_bind().dialect.name == "postgresql"
    except Exception:  # noqa: BLE001
        return False


def _get_rate_row(
    db: Session, key: str, *, for_update: bool = False
):
    from sqlalchemy import select

    from .models import LoginRateRow, db_get

    if for_update and _is_postgres(db):
        stmt = select(LoginRateRow).where(LoginRateRow.rate_key == key).with_for_update()
        return db.scalars(stmt).first()
    return db_get(db, LoginRateRow, key)


def _load_db_times(db: Session, key: str, *, for_update: bool = False) -> list[float]:
    row = _get_rate_row(db, key, for_update=for_update)
    if row is None:
        return []
    try:
        raw = json.loads(row.failures_json or "[]")
    except (TypeError, ValueError, json.JSONDecodeError):
        return []
    if not isinstance(raw, list):
        return []
    out: list[float] = []
    for item in raw:
        try:
            out.append(float(item))
        except (TypeError, ValueError):
            continue
    return out


def _save_db_times(db: Session, key: str, times: list[float]) -> None:
    from sqlalchemy.exc import IntegrityError

    from .models import LoginRateRow, utcnow

    payload = json.dumps(times)
    row = _get_rate_row(db, key, for_update=True)
    if row is None:
        try:
            db.add(
                LoginRateRow(
                    rate_key=key,
                    failures_json=payload,
                    updated_at=utcnow(),
                )
            )
            db.commit()
            return
        except IntegrityError:
            db.rollback()
            row = _get_rate_row(db, key, for_update=True)
            if row is None:
                return
    row.failures_json = payload
    row.updated_at = utcnow()
    db.commit()


def _check_bucket_limit(times: list[float], limit: int, now: float) -> None:
    from .api_messages import LOGIN_RATE_LIMITED

    if len(times) >= limit:
        oldest = times[0]
        wait = LOCKOUT_SEC - (now - oldest)
        if wait > 0:
            raise PermissionError(
                LOGIN_RATE_LIMITED.format(seconds=int(wait) + 1)
            )


def assert_login_allowed(key: str, db: Session | None = None) -> None:
    """超限时抛 PermissionError（由路由映射为 429）。"""
    now = time.time()
    user_key = _secondary_user_key(key)
    primary_limit = MAX_USER_FAILURES if (key or "").startswith("user|") else MAX_FAILURES
    if db is not None:
        _maybe_prune_expired_db_rows(db, now)
        times = _prune_times(_load_db_times(db, key), now)
        _check_bucket_limit(times, primary_limit, now)
        if user_key:
            utimes = _prune_times(_load_db_times(db, user_key), now)
            _check_bucket_limit(utimes, MAX_USER_FAILURES, now)
        return

    with _lock:
        _prune(key, now)
        _check_bucket_limit(_failures.get(key, []), primary_limit, now)
        if user_key:
            _prune(user_key, now)
            _check_bucket_limit(_failures.get(user_key, []), MAX_USER_FAILURES, now)


def note_login_failure(key: str, db: Session | None = None) -> None:
    now = time.time()
    user_key = _secondary_user_key(key)
    if db is not None:
        _maybe_prune_expired_db_rows(db, now)
        times = _prune_times(_load_db_times(db, key, for_update=True), now)
        times.append(now)
        _save_db_times(db, key, times)
        if user_key:
            utimes = _prune_times(_load_db_times(db, user_key, for_update=True), now)
            utimes.append(now)
            _save_db_times(db, user_key, utimes)
        return
    with _lock:
        _prune(key, now)
        _failures[key].append(now)
        if user_key:
            _prune(user_key, now)
            _failures[user_key].append(now)


def note_login_success(key: str, db: Session | None = None) -> None:
    user_key = _secondary_user_key(key)
    if db is not None:
        deleted = False
        for k in (key, user_key):
            if not k:
                continue
            row = _get_rate_row(db, k, for_update=True)
            if row is not None:
                db.delete(row)
                deleted = True
        if deleted:
            db.commit()
        return
    with _lock:
        _failures.pop(key, None)
        if user_key:
            _failures.pop(user_key, None)


def reset_for_tests() -> None:
    global _last_db_prune
    with _lock:
        _failures.clear()
        _last_db_prune = 0.0
    try:
        from .db import session_factory

        factory = session_factory()
        if factory is None:
            return
        from sqlalchemy import delete

        from .models import LoginRateRow

        db = factory()
        try:
            db.execute(delete(LoginRateRow))
            db.commit()
        finally:
            db.close()
    except (OSError, RuntimeError, TypeError, ValueError, ImportError):
        pass
