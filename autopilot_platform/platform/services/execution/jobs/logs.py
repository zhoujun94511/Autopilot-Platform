"""任务日志存取（支持 MC_STORAGE=s3 镜像写入与跨副本回源读取）。"""

from __future__ import annotations

import logging

from ....artifacts.report_object_store import delete_job_blob, get_job_blob, put_job_blob
from .lifecycle import job_is_terminal, job_log_exists as _job_log_exists
from .log_window import (
    _log_lock,
    append_job_log as _append_job_log,
    job_log_path,
    read_job_log as _read_job_log,
    read_job_log_event as _read_job_log_event,
    remove_job_log as _remove_job_log,
)

log = logging.getLogger("autopilot_platform.platform.job_logs")

_S3_CATEGORY = "job_logs"


def _try_restore_job_log_from_s3(job_id: str) -> bool:
    try:
        path = job_log_path(job_id)
    except ValueError:
        return False
    try:
        return get_job_blob(_S3_CATEGORY, job_id, path.name, path)
    except Exception as exc:  # noqa: BLE001
        log.warning("Failed to restore job log %s from S3: %s", job_id, exc)
        return False


def append_job_log(
    job_id: str,
    text: str,
    *,
    replace: bool = False,
    max_bytes: int = 2_000_000,
) -> dict:
    if not replace:
        try:
            path = job_log_path(job_id)
            path.parent.mkdir(parents=True, exist_ok=True)
            with _log_lock(path):
                if not path.is_file():
                    _try_restore_job_log_from_s3(job_id)
        except ValueError:
            pass
    result = _append_job_log(job_id, text, replace=replace, max_bytes=max_bytes)
    if result.get("stored"):
        try:
            path = job_log_path(job_id)
            put_job_blob(_S3_CATEGORY, job_id, path.name, path)
        except Exception as exc:  # noqa: BLE001
            log.warning("Failed to mirror job log %s to S3: %s", job_id, exc)
    return result


def read_job_log(job_id: str, *, tail: int = 0) -> tuple[str, dict]:
    try:
        return _read_job_log(job_id, tail=tail)
    except FileNotFoundError:
        if _try_restore_job_log_from_s3(job_id):
            return _read_job_log(job_id, tail=tail)
        raise


def read_job_log_event(job_id: str, offset: int) -> tuple[str, int, int, bool]:
    try:
        path = job_log_path(job_id)
    except ValueError:
        return _read_job_log_event(job_id, offset)
    if not path.is_file():
        _try_restore_job_log_from_s3(job_id)
    return _read_job_log_event(job_id, offset)


def read_job_log_since(job_id: str, offset: int) -> tuple[str, int]:
    text, _, end, _ = read_job_log_event(job_id, max(0, offset))
    return text, end


def job_log_exists(job_id: str) -> bool:
    if _job_log_exists(job_id):
        return True
    if _try_restore_job_log_from_s3(job_id):
        return _job_log_exists(job_id)
    return False


def delete_job_log(job_id: str, *, raise_on_s3_error: bool = False) -> bool:
    path = job_log_path(job_id)
    local_deleted = _remove_job_log(job_id)
    s3_deleted = False
    try:
        s3_deleted = delete_job_blob(
            _S3_CATEGORY,
            job_id,
            path.name,
            raise_on_error=raise_on_s3_error,
        )
    except Exception as exc:  # noqa: BLE001
        log.warning("Failed to delete job log %s from S3: %s", job_id, exc)
        if raise_on_s3_error:
            raise
    return bool(local_deleted or s3_deleted)


remove_job_log = delete_job_log


__all__ = [
    "append_job_log",
    "delete_job_log",
    "job_is_terminal",
    "job_log_exists",
    "read_job_log",
    "read_job_log_since",
    "read_job_log_event",
    "remove_job_log",
]
