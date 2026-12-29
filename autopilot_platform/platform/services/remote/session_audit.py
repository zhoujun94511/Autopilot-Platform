"""Thread-safe per-session append-only JSONL audit and replay log for remote sessions."""

from __future__ import annotations

import json
import os
import re
import tempfile
import threading
import weakref
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ...core.settings import data_dir

MAX_AUDIT_LINES = 2000
_REDACTED = "[REDACTED]"
_SAFE_SESSION_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,128}$")
_SECRET_KEY_SUBSTRINGS = (
    "password",
    "passwd",
    "pwd",
    "token",
    "secret",
    "api_key",
    "apikey",
    "credential",
    "authorization",
    "cookie",
    "private_key",
    "passcode",
    "otp",
)
_SENSITIVE_FIELD_KEYS = frozenset({"text", "input", "value", "content"})

_LOCKS_GUARD = threading.Lock()
_SESSION_LOCKS: weakref.WeakValueDictionary[str, threading.RLock] = (
    weakref.WeakValueDictionary()
)


def _session_lock(session_id: str) -> threading.RLock:
    with _LOCKS_GUARD:
        lock = _SESSION_LOCKS.get(session_id)
        if lock is None:
            lock = threading.RLock()
            _SESSION_LOCKS[session_id] = lock
        return lock


def _validate_session_id(session_id: str) -> str:
    clean = (session_id or "").strip()
    if (
        not clean
        or clean in (".", "..")
        or ".." in clean
        or not _SAFE_SESSION_ID_RE.match(clean)
    ):
        raise ValueError("invalid session_id")
    return clean


def _audit_file_path(session_id: str) -> Path:
    safe_sid = _validate_session_id(session_id)
    audit_dir = (data_dir() / "remote_audit").resolve()
    audit_dir.mkdir(parents=True, exist_ok=True)
    target = (audit_dir / f"{safe_sid}.jsonl").resolve()
    if target.parent != audit_dir:
        raise ValueError("invalid session_id")
    return target


def _key_suggests_secret(key: str) -> bool:
    lowered = key.strip().lower()
    if not lowered:
        return False
    return any(sub in lowered for sub in _SECRET_KEY_SUBSTRINGS)


def _sanitize_value(value: Any, *, sensitive: bool) -> Any:
    if isinstance(value, dict):
        sanitized: dict[str, Any] = {}
        for raw_key, item in value.items():
            key = str(raw_key)
            lowered = key.strip().lower()
            if _key_suggests_secret(key) or (
                sensitive and lowered in _SENSITIVE_FIELD_KEYS
            ):
                sanitized[key] = _REDACTED
            else:
                sanitized[key] = _sanitize_value(item, sensitive=sensitive)
        return sanitized
    if isinstance(value, list):
        return [_sanitize_value(item, sensitive=sensitive) for item in value]
    if isinstance(value, tuple):
        return [_sanitize_value(item, sensitive=sensitive) for item in value]
    return value


def _trim_if_needed_unlocked(path: Path) -> None:
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return
    if len(lines) <= MAX_AUDIT_LINES:
        return
    kept = lines[-MAX_AUDIT_LINES:]
    content = "\n".join(kept) + "\n"
    fd, tmp_name = tempfile.mkstemp(
        prefix=".remote_audit-",
        suffix=".tmp",
        dir=str(path.parent),
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, path)
    except OSError:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def record_remote_action(
    session_id: str,
    *,
    actor: str,
    action: str,
    payload: dict[str, Any] | None = None,
    sensitive: bool = False,
) -> dict[str, Any]:
    """Append a single remote action audit entry for a session."""
    safe_sid = _validate_session_id(session_id)
    clean_action = (action or "").strip()
    if not clean_action:
        raise ValueError("action is required")

    raw_payload = dict(payload) if isinstance(payload, dict) else {}
    sanitized_payload = _sanitize_value(raw_payload, sensitive=sensitive)

    entry: dict[str, Any] = {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "session_id": safe_sid,
        "actor": (actor or "").strip(),
        "action": clean_action,
        "payload": sanitized_payload,
    }
    line = json.dumps(entry, ensure_ascii=False, separators=(",", ":")) + "\n"

    path = _audit_file_path(safe_sid)
    with _session_lock(safe_sid):
        with path.open("a", encoding="utf-8") as fh:
            fh.write(line)
            fh.flush()
        _trim_if_needed_unlocked(path)

    return entry


def list_remote_actions(
    session_id: str,
    *,
    limit: int = 500,
) -> list[dict[str, Any]]:
    """Return chronological remote action audit/replay events for a session."""
    safe_sid = _validate_session_id(session_id)
    if limit <= 0:
        return []
    capped_limit = min(int(limit), MAX_AUDIT_LINES)

    path = _audit_file_path(safe_sid)
    with _session_lock(safe_sid):
        if not path.is_file():
            return []
        try:
            raw_lines = path.read_text(encoding="utf-8").splitlines()
        except OSError:
            return []

    events: list[dict[str, Any]] = []
    for raw_line in raw_lines:
        stripped = raw_line.strip()
        if not stripped:
            continue
        try:
            parsed = json.loads(stripped)
        except ValueError:
            continue
        if isinstance(parsed, dict):
            events.append(parsed)

    if len(events) > capped_limit:
        return events[-capped_limit:]
    return events
