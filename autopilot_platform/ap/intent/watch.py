"""APPROVED 意图用例轮询拉取状态。"""

from __future__ import annotations

import json
import os
import tempfile
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Any

_SEEN_LOCKS_GUARD = threading.Lock()
_SEEN_LOCKS: dict[str, threading.RLock] = {}


def _seen_thread_lock(key: str) -> threading.RLock:
    with _SEEN_LOCKS_GUARD:
        lock = _SEEN_LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _SEEN_LOCKS[key] = lock
        return lock


@contextmanager
def _seen_file_lock(path: Path, *, timeout: float = 10.0):
    path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = path.with_suffix(".lock")
    with _seen_thread_lock(str(lock_path.resolve())):
        try:
            from ..runtime.file_lock import exclusive_file_lock
        except ImportError:
            yield
            return
        with exclusive_file_lock(str(lock_path), timeout=timeout):
            yield


def seen_state_path(project_dir: str | Path) -> Path:
    return Path(project_dir) / ".autopilot" / "intent_import_seen.json"


def load_seen_revisions(project_dir: str | Path) -> dict[str, str]:
    """加载已导入用例及其 revision_id 映射（兼容旧版仅含 logical_case_ids 列表的 JSON）。"""
    path = seen_state_path(project_dir)
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    if not isinstance(data, dict):
        return {}
    out: dict[str, str] = {}
    ids = data.get("logical_case_ids")
    if isinstance(ids, list):
        for x in ids:
            cid = str(x or "").strip()
            if cid:
                out[cid] = ""
    revs = data.get("case_revisions")
    if isinstance(revs, dict):
        for k, v in revs.items():
            cid = str(k or "").strip()
            if cid:
                out[cid] = str(v or "").strip()
    return out


def _save_seen_revisions_unlocked(project_dir: str | Path, revisions: dict[str, str]) -> Path:
    path = seen_state_path(project_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    clean = {str(k).strip(): str(v or "").strip() for k, v in (revisions or {}).items() if str(k).strip()}
    payload = {
        "logical_case_ids": sorted(clean.keys()),
        "case_revisions": {k: clean[k] for k in sorted(clean.keys())},
    }
    tmp = tempfile.NamedTemporaryFile(mode="w", dir=path.parent, encoding="utf-8", delete=False)
    try:
        with tmp:
            tmp.write(json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
        os.replace(tmp.name, path)
    finally:
        Path(tmp.name).unlink(missing_ok=True)
    return path


def save_seen_revisions(project_dir: str | Path, revisions: dict[str, str]) -> Path:
    path = seen_state_path(project_dir)
    with _seen_file_lock(path):
        return _save_seen_revisions_unlocked(project_dir, revisions)


def load_seen_ids(project_dir: str | Path) -> set[str]:
    return set(load_seen_revisions(project_dir).keys())


def save_seen_ids(project_dir: str | Path, ids: set[str]) -> Path:
    path = seen_state_path(project_dir)
    with _seen_file_lock(path):
        existing = load_seen_revisions(project_dir)
        merged = {str(cid).strip(): existing.get(str(cid).strip(), "") for cid in (ids or set()) if str(cid).strip()}
        return _save_seen_revisions_unlocked(project_dir, merged)


def filter_new_cases(
    cases: list[dict[str, Any]],
    seen: set[str] | dict[str, str],
) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for case in cases or []:
        if not isinstance(case, dict):
            continue
        cid = str(case.get("logical_case_id") or case.get("id") or "").strip()
        if not cid:
            continue
        rev = str(case.get("revision_id") or "").strip()
        if isinstance(seen, dict):
            if cid in seen:
                prev_rev = seen[cid]
                if not rev or prev_rev == rev:
                    continue
        elif cid in seen:
            continue
        out.append(case)
    return out
