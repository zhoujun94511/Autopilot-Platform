"""报告与任务日志的 S3/MinIO 对象存储辅助（MC_STORAGE=s3 启用，本地模式无操作）。"""

from __future__ import annotations

import logging
import os
import tempfile
import threading
from pathlib import Path
from typing import Any

from ..core.settings import (
    s3_bucket,
    s3_endpoint_url,
    s3_prefix,
    s3_region,
    storage_backend,
)

log = logging.getLogger("autopilot_platform.platform.report_object_store")

_client_lock = threading.Lock()
_cached_client: Any = None
_cached_key: tuple[str, str] | None = None


def reset_report_object_store() -> None:
    """测试用：清空缓存的 S3 客户端。"""
    global _cached_client, _cached_key
    with _client_lock:
        _cached_client = None
        _cached_key = None


def _sanitize_segment(raw: str, *, fallback: str = "item") -> str:
    cleaned = "".join(c if c.isalnum() or c in "-_." else "_" for c in (raw or "").strip())
    cleaned = cleaned.strip(".")
    if not cleaned or cleaned in (".", ".."):
        return fallback
    return cleaned[:128]


def _object_key(category: str, job_id: str, name: str) -> str:
    cat = _sanitize_segment(category, fallback="misc")
    jid = _sanitize_segment(job_id, fallback="job")
    fname = _sanitize_segment(name, fallback="blob")
    return f"{s3_prefix()}{cat}/{jid}/{fname}"


def _get_s3_client() -> Any:
    global _cached_client, _cached_key
    endpoint = s3_endpoint_url()
    region = s3_region()
    cache_key = (endpoint, region)
    with _client_lock:
        if _cached_client is not None and _cached_key == cache_key:
            return _cached_client
        # noinspection PyPackageRequirements
        import boto3

        kwargs: dict[str, str] = {}
        if endpoint:
            kwargs["endpoint_url"] = endpoint
        if region:
            kwargs["region_name"] = region
        client = boto3.client("s3", **kwargs)
        _cached_client = client
        _cached_key = cache_key
        return client


def put_job_blob(
    category: str,
    job_id: str,
    name: str,
    path_or_bytes: Path | str | bytes | bytearray | memoryview,
) -> str | None:
    """将任务日志/报告对象镜像上传至 S3/MinIO；非 S3 模式返回 None。"""
    if storage_backend() != "s3":
        return None
    bucket = s3_bucket()
    if not bucket:
        log.warning("MC_STORAGE=s3 but MC_S3_BUCKET is empty; skip put_job_blob")
        return None
    key = _object_key(category, job_id, name)
    client = _get_s3_client()
    if isinstance(path_or_bytes, (bytes, bytearray, memoryview)):
        client.put_object(Bucket=bucket, Key=key, Body=bytes(path_or_bytes))
    else:
        src = Path(path_or_bytes)
        if not src.is_file():
            return None
        client.upload_file(str(src), bucket, key)
    return f"s3://{bucket}/{key}"


def get_job_blob(
    category: str,
    job_id: str,
    name: str,
    local_dest: Path | str,
) -> bool:
    """从 S3/MinIO 拉取任务日志/报告对象至本地目标路径；非 S3 模式或缺失返回 False。"""
    if storage_backend() != "s3":
        return False
    bucket = s3_bucket()
    if not bucket:
        return False
    key = _object_key(category, job_id, name)
    dest = Path(local_dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        client = _get_s3_client()
        fd, tmp_name = tempfile.mkstemp(dir=dest.parent, prefix=".s3-blob-", suffix=".tmp")
        os.close(fd)
        tmp_path = Path(tmp_name)
        client.download_file(bucket, key, str(tmp_path))
        os.replace(tmp_path, dest)
        tmp_path = None
        return True
    except Exception as exc:  # noqa: BLE001
        log.debug("get_job_blob(%s, %s, %s) failed: %s", category, job_id, name, exc)
        return False
    finally:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)


def _is_s3_not_found(exc: Exception) -> bool:
    if isinstance(exc, FileNotFoundError):
        return True
    response = getattr(exc, "response", None)
    if not isinstance(response, dict):
        return False
    err_info = response.get("Error")
    if isinstance(err_info, dict):
        code = str(err_info.get("Code") or "").strip()
        if code in ("404", "NoSuchKey", "NotFound"):
            return True
    meta = response.get("ResponseMetadata")
    if isinstance(meta, dict):
        try:
            if int(meta.get("HTTPStatusCode") or 0) == 404:
                return True
        except (TypeError, ValueError):
            pass
    return False


def delete_job_blob(
    category: str,
    job_id: str,
    name: str,
    *,
    raise_on_error: bool = False,
) -> bool:
    """从 S3/MinIO 删除任务日志/报告对象；非 S3 模式、对象不存在或失败返回 False（raise_on_error=True 时异常透传）。"""
    if storage_backend() != "s3":
        return False
    bucket = s3_bucket()
    if not bucket:
        return False
    key = _object_key(category, job_id, name)
    try:
        client = _get_s3_client()
        if hasattr(client, "head_object"):
            try:
                client.head_object(Bucket=bucket, Key=key)
            except Exception as exc:  # noqa: BLE001
                if _is_s3_not_found(exc):
                    return False
                raise
        client.delete_object(Bucket=bucket, Key=key)
        return True
    except Exception as exc:  # noqa: BLE001
        log.warning("delete_job_blob(%s, %s, %s) failed: %s", category, job_id, name, exc)
        if raise_on_error:
            raise
        return False
