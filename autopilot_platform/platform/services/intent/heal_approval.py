"""Self-healing locator approval queue backed by atomic JSON persistence."""

from __future__ import annotations

import json
import os
import tempfile
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

from ...core.settings import data_dir

HealStatus = Literal["pending", "approved", "rejected"]
HealDecision = Literal["approved", "rejected"]

VALID_HEAL_STATUSES: frozenset[str] = frozenset({"pending", "approved", "rejected"})
_LOCK = threading.RLock()


def _store_path() -> Path:
    return data_dir() / "intent_heals.json"


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _load_records_unlocked() -> list[dict[str, Any]]:
    path = _store_path()
    if not path.is_file():
        return []
    try:
        raw = path.read_text(encoding="utf-8").strip()
        if not raw:
            return []
        parsed = json.loads(raw)
        if not isinstance(parsed, list):
            return []
        return [dict(item) for item in parsed if isinstance(item, dict)]
    except (OSError, ValueError, TypeError):
        return []


def _save_records_unlocked(records: list[dict[str, Any]]) -> None:
    path = _store_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(records, ensure_ascii=False, indent=2)
    fd, tmp_name = tempfile.mkstemp(
        prefix=".intent_heals-",
        suffix=".tmp",
        dir=str(path.parent),
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, path)
    except OSError:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def submit_heal_proposal(
    *,
    project_id: str,
    case_name: str,
    old_locator: str,
    new_locator: str,
    intent_id: str = "",
    confidence: float = 0.0,
    job_id: str = "",
    submitted_by: str = "",
) -> dict[str, Any]:
    clean_project_id = (project_id or "").strip()
    clean_case_name = (case_name or "").strip()
    clean_old = (old_locator or "").strip()
    clean_new = (new_locator or "").strip()
    if not clean_project_id:
        raise ValueError("project_id is required")
    if not clean_case_name:
        raise ValueError("case_name is required")
    if not clean_old:
        raise ValueError("old_locator is required")
    if not clean_new:
        raise ValueError("new_locator is required")
    conf = float(confidence)
    if conf < 0.0 or conf > 1.0:
        raise ValueError("confidence must be between 0.0 and 1.0")

    record: dict[str, Any] = {
        "id": uuid.uuid4().hex,
        "project_id": clean_project_id,
        "case_name": clean_case_name,
        "intent_id": (intent_id or "").strip(),
        "old_locator": clean_old,
        "new_locator": clean_new,
        "confidence": conf,
        "status": "pending",
        "job_id": (job_id or "").strip(),
        "submitted_by": (submitted_by or "").strip(),
        "reviewed_by": "",
        "review_note": "",
        "created_at": _now_iso(),
        "reviewed_at": None,
    }

    with _LOCK:
        records = _load_records_unlocked()
        records.append(record)
        _save_records_unlocked(records)

    return dict(record)


def get_heal_proposal(heal_id: str) -> dict[str, Any] | None:
    clean_id = (heal_id or "").strip()
    if not clean_id:
        return None
    with _LOCK:
        records = _load_records_unlocked()
        for item in records:
            if str(item.get("id") or "") == clean_id:
                return dict(item)
    return None


def list_heal_proposals(
    *,
    project_id: str = "",
    status: str = "",
) -> list[dict[str, Any]]:
    clean_project = (project_id or "").strip()
    clean_status = (status or "").strip().lower()
    if clean_status and clean_status not in VALID_HEAL_STATUSES:
        raise ValueError(f"invalid status: {clean_status}")

    with _LOCK:
        records = _load_records_unlocked()

    filtered: list[dict[str, Any]] = []
    for item in reversed(records):
        if clean_project and str(item.get("project_id") or "") != clean_project:
            continue
        if clean_status and str(item.get("status") or "").lower() != clean_status:
            continue
        filtered.append(dict(item))
    return filtered


def review_heal_proposal(
    heal_id: str,
    *,
    decision: HealDecision,
    reviewer: str,
    note: str = "",
) -> dict[str, Any]:
    clean_id = (heal_id or "").strip()
    if not clean_id:
        raise LookupError("heal proposal not found")
    if decision not in ("approved", "rejected"):
        raise ValueError(f"invalid decision: {decision}")

    with _LOCK:
        records = _load_records_unlocked()
        target: dict[str, Any] | None = None
        for item in records:
            if str(item.get("id") or "") == clean_id:
                target = item
                break
        if target is None:
            raise LookupError(f"heal proposal not found: {clean_id}")
        current_status = str(target.get("status") or "")
        if current_status != "pending":
            raise ValueError(
                f"heal proposal {clean_id} cannot transition from '{current_status}' to '{decision}'"
            )
        target["status"] = decision
        target["reviewed_by"] = (reviewer or "").strip()
        target["review_note"] = (note or "").strip()
        target["reviewed_at"] = _now_iso()
        _save_records_unlocked(records)
        return dict(target)
