"""远控设备日志内存总线。

浏览器 SSE 与 Runner HTTP 投递共用；**不**走 media/frame 队列，避免与画面竞态。
"""

from __future__ import annotations

import threading
import time
from collections import deque

from ...core.redis_backplane import get_backplane

MAX_BUFFER = 4000
MAX_LINE = 8192
REPLAY_CAP = 1000

_lock = threading.Lock()
_states: dict[str, "_State"] = {}
_closed_sessions: dict[str, float] = {}


class _State:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.cv = threading.Condition(self.lock)
        self.lines: deque[str] = deque(maxlen=MAX_BUFFER)
        self.seq = 0
        self.subscribers = 0
        self.closed = False


def _peek_state(session_id: str) -> "_State | None":
    sid = (session_id or "").strip()
    with _lock:
        return _states.get(sid)


def _state(session_id: str) -> _State:
    sid = (session_id or "").strip()
    with _lock:
        found = _states.get(sid)
        if found is None or found.closed:
            found = _State()
            _states[sid] = found
        _closed_sessions.pop(sid, None)
        return found


def is_closed(session_id: str) -> bool:
    sid = (session_id or "").strip()
    with _lock:
        st = _states.get(sid)
        if st is not None:
            return st.closed
        return sid in _closed_sessions


def drop(session_id: str) -> None:
    sid = (session_id or "").strip()
    if not sid:
        return
    now = time.monotonic()
    with _lock:
        st = _states.pop(sid, None)
        if len(_closed_sessions) > 2048:
            cutoff = now - 600.0
            stale = [key for key, ts in _closed_sessions.items() if ts < cutoff]
            for key in stale:
                _closed_sessions.pop(key, None)
        _closed_sessions[sid] = now
    if st is not None:
        with st.cv:
            st.closed = True
            st.cv.notify_all()
    bp = get_backplane()
    if bp.is_redis_enabled():
        bp.publish_json(
            f"ap:remote:logs:{sid}",
            {"type": "drop", "session_id": sid},
        )


def append(session_id: str, lines: list[str]) -> int:
    sid = (session_id or "").strip()
    if not sid:
        return 0
    with _lock:
        if sid in _closed_sessions:
            return 0
        st = _states.get(sid)
        if st is not None and st.closed:
            return 0
    cleaned: list[str] = []
    for raw in lines:
        text = str(raw).replace("\r", " ").replace("\n", " ").strip()
        if not text:
            continue
        cleaned.append(text[:MAX_LINE])
    if not cleaned:
        return 0
    with _lock:
        if sid in _closed_sessions:
            return 0
        st = _states.get(sid)
        if st is None:
            st = _State()
            _states[sid] = st
        elif st.closed:
            return 0
    with st.cv:
        if st.closed:
            return 0
        st.lines.extend(cleaned)
        st.seq += len(cleaned)
        st.cv.notify_all()
    bp = get_backplane()
    if bp.is_redis_enabled():
        bp.publish_json(
            f"ap:remote:logs:{sid}",
            {"type": "lines", "session_id": sid, "lines": cleaned},
        )
    return len(cleaned)


def subscribe(session_id: str) -> tuple[int, list[str]]:
    sid = (session_id or "").strip()
    with _lock:
        if sid in _closed_sessions:
            return 0, []
        st = _states.get(sid)
        if st is not None and st.closed:
            return st.seq, []
        if st is None:
            st = _State()
            _states[sid] = st
    with st.cv:
        if st.closed:
            return st.seq, []
        st.subscribers += 1
        snapshot = list(st.lines)
        if len(snapshot) > REPLAY_CAP:
            snapshot = snapshot[-REPLAY_CAP:]
        return st.seq, snapshot


def unsubscribe(session_id: str) -> int:
    st = _peek_state(session_id)
    if st is None:
        return 0
    with st.cv:
        st.subscribers = max(0, st.subscribers - 1)
        n = st.subscribers
        st.cv.notify_all()
        return n


def subscriber_count(session_id: str) -> int:
    st = _peek_state(session_id)
    if st is None:
        return 0
    with st.lock:
        return st.subscribers


def wait_lines(session_id: str, cursor: int, timeout: float) -> tuple[int, list[str]]:
    sid = (session_id or "").strip()
    with _lock:
        if sid in _closed_sessions:
            return cursor, []
        st = _states.get(sid)
        if st is None:
            st = _State()
            _states[sid] = st
    deadline = time.monotonic() + max(0.05, float(timeout))
    with st.cv:
        while st.seq <= cursor:
            if st.closed:
                return cursor, []
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return cursor, []
            st.cv.wait(remaining)
        if st.closed:
            return cursor, []
        n_new = st.seq - cursor
        buf = list(st.lines)
        out = buf if n_new >= len(buf) else buf[-n_new:]
        return st.seq, out
