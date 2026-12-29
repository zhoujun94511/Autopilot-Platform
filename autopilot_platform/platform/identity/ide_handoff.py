"""IDE → 浏览器一次性交接码（不把 JWT 写进 URL）。

优先写入共享数据库 ``ops_locks``（``ih:<sha256[:60]>``），支持多 worker 跨进程单次兑换；
未初始化 DB 引擎的纯内存单测自动回退到进程内字典。
"""

from __future__ import annotations

import hashlib
import os
import secrets
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from sqlalchemy.orm import Session

# 默认 10 分钟：覆盖浏览器冷启动 / 前端首次编译，仍远短于 access token。
_DEFAULT_TTL_SEC = 600
_MIN_TTL_SEC = 120
_MAX_TTL_SEC = 1800
_DB_KEY_PREFIX = "ih:"


def handoff_ttl_sec() -> int:
    raw = os.environ.get("MC_IDE_HANDOFF_TTL_SEC", "").strip()
    if raw:
        try:
            return max(_MIN_TTL_SEC, min(_MAX_TTL_SEC, int(raw)))
        except ValueError:
            pass
    return _DEFAULT_TTL_SEC


_lock = threading.Lock()
_store: dict[str, tuple[str, float]] = {}  # sha256(code) -> (user_id, expires_at)


def _hash(code: str) -> str:
    return hashlib.sha256((code or "").encode("utf-8")).hexdigest()


def _db_key(digest: str) -> str:
    return f"{_DB_KEY_PREFIX}{digest[:60]}"


def _purge_unlocked(now: float) -> None:
    dead = [k for k, (_uid, exp) in _store.items() if exp <= now]
    for k in dead:
        del _store[k]


def _resolve_db_session(db: Session | None) -> tuple[Session | None, bool]:
    if db is not None:
        return db, False
    try:
        from ..core.db import session_factory

        factory = session_factory()
        if factory is None:
            return None, False
        return factory(), True
    except (ImportError, OSError, RuntimeError, TypeError, ValueError):
        return None, False


def issue(user_id: str, *, db: Session | None = None) -> tuple[str, int]:
    """签发一次性码；同一用户只保留最新一张。返回 (code, ttl_sec)。"""
    uid = (user_id or "").strip()
    if not uid:
        raise ValueError("user_id required")
    ttl = handoff_ttl_sec()
    raw = secrets.token_urlsafe(32)
    digest = _hash(raw)

    sess, owns_sess = _resolve_db_session(db)
    if sess is not None:
        try:
            from sqlalchemy import delete, or_

            from ..core.models import OpsLockRow

            now_dt = datetime.now(timezone.utc)
            exp_dt = now_dt + timedelta(seconds=ttl)
            sess.execute(
                delete(OpsLockRow).where(
                    OpsLockRow.name.like(f"{_DB_KEY_PREFIX}%"),
                    or_(
                        OpsLockRow.lease_until <= now_dt,
                        OpsLockRow.holder == uid,
                    ),
                )
            )
            sess.add(
                OpsLockRow(
                    name=_db_key(digest),
                    holder=uid,
                    lease_until=exp_dt,
                    updated_at=now_dt,
                )
            )
            sess.commit()
            return raw, ttl
        except Exception:  # noqa: BLE001
            sess.rollback()
        finally:
            if owns_sess:
                sess.close()

    now = time.time()
    exp = now + ttl
    with _lock:
        _purge_unlocked(now)
        stale = [k for k, (u, _) in _store.items() if u == uid]
        for k in stale:
            del _store[k]
        _store[digest] = (uid, exp)
    return raw, ttl


def consume(code: str, *, db: Session | None = None) -> str | None:
    """单次兑换。成功返回 user_id，失败返回 None。"""
    raw = (code or "").strip()
    if not raw:
        return None
    digest = _hash(raw)

    sess, owns_sess = _resolve_db_session(db)
    if sess is not None:
        try:
            from sqlalchemy import delete

            from ..core.models import OpsLockRow, db_get

            now_dt = datetime.now(timezone.utc)
            key = _db_key(digest)
            row = db_get(sess, OpsLockRow, key)
            if row is not None:
                exp_dt = row.lease_until
                if exp_dt is not None and exp_dt.tzinfo is None:
                    exp_dt = exp_dt.replace(tzinfo=timezone.utc)
                if exp_dt is None or exp_dt <= now_dt:
                    sess.execute(delete(OpsLockRow).where(OpsLockRow.name == key))
                    sess.commit()
                    return None
                uid = (row.holder or "").strip()
                res = sess.execute(
                    delete(OpsLockRow)
                    .where(
                        OpsLockRow.name == key,
                        OpsLockRow.holder == uid,
                    )
                    .execution_options(synchronize_session=False)
                )
                deleted = int(getattr(res, "rowcount", 0) or 0)
                sess.commit()
                if deleted == 1 and uid:
                    return uid
                return None
        except Exception:  # noqa: BLE001
            sess.rollback()
        finally:
            if owns_sess:
                sess.close()

    now = time.time()
    with _lock:
        _purge_unlocked(now)
        mem_row = _store.pop(digest, None)
    if mem_row is None:
        return None
    uid, exp = mem_row
    if exp <= now:
        return None
    return uid


def reset_for_tests() -> None:
    with _lock:
        _store.clear()
    sess, owns_sess = _resolve_db_session(None)
    if sess is not None:
        try:
            from sqlalchemy import delete

            from ..core.models import OpsLockRow

            sess.execute(delete(OpsLockRow).where(OpsLockRow.name.like(f"{_DB_KEY_PREFIX}%")))
            sess.commit()
        except Exception:  # noqa: BLE001
            sess.rollback()
        finally:
            if owns_sess:
                sess.close()
