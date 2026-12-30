"""制品存储抽象：本地默认；MC_STORAGE=s3 时走 S3（需 boto3）。"""

from __future__ import annotations

from ..core import api_messages as msg

import os
import shutil
import uuid
import zipfile
from collections.abc import Callable
from pathlib import Path
from typing import Protocol

from autopilot_platform.core.safe_zip import safe_extractall

from ..core.settings import (
    artifacts_root,
    s3_bucket,
    s3_cache_max_mb,
    s3_endpoint_url,
    s3_prefix,
    s3_region,
    storage_backend,
)
from ..core.storage_paths import resolve_file_under_root


class ArtifactStore(Protocol):
    def put_zip(self, artifact_id: str, data: bytes) -> tuple[str, str]:
        """返回 (stored_uri, extract_path)。extract_path 为本机可执行工程根。"""

    def put_zip_path(self, artifact_id: str, source: Path) -> tuple[str, str]:
        """从临时文件存储，避免将整个 zip 载入内存。"""

    def resolve_zip_path(self, stored_uri: str) -> Path:
        """供 FileResponse / 下载：保证返回本地 zip 路径（S3 会拉到缓存）。"""

    def ensure_extracted(
        self, artifact_id: str, stored_uri: str, extract_path: str = ""
    ) -> str:
        """确保本机存在可执行的解压目录；缺失时按需从存储重新解压（原子目录替换）。"""

    def delete(self, artifact_id: str, stored_uri: str) -> None:
        """删除本地/远端制品文件（忽略缺失）。"""


def _swap_extracted_dir(root: Path, stage_dir: Path, token: str) -> Path:
    """将临时解压目录原子替换到 ``root/project``，并清理旧目录。"""
    extract_dir = root / "project"
    old_dir: Path | None = None
    try:
        if extract_dir.exists():
            old_dir = root / f".project.{token}.old"
            os.replace(extract_dir, old_dir)
        os.replace(stage_dir, extract_dir)
    except OSError:
        shutil.rmtree(extract_dir, ignore_errors=True)
        os.replace(stage_dir, extract_dir)
    finally:
        if old_dir is not None and old_dir.exists():
            shutil.rmtree(old_dir, ignore_errors=True)
    return _detect_project_root(extract_dir).resolve()


def _atomic_extract_zip(root: Path, zip_path: Path) -> Path:
    """将已有 zip 解压到同级临时目录后原子替换 ``root/project``。"""
    root.mkdir(parents=True, exist_ok=True)
    token = uuid.uuid4().hex
    stage_dir = root / f".project.{token}.stage"
    stage_dir.mkdir(parents=True, exist_ok=True)
    try:
        with zipfile.ZipFile(zip_path, "r") as zf:
            safe_extractall(zf, stage_dir)
    except zipfile.BadZipFile:
        shutil.rmtree(stage_dir, ignore_errors=True)
        raise ValueError(msg.UPLOAD_MUST_ZIP) from None
    except Exception:
        shutil.rmtree(stage_dir, ignore_errors=True)
        raise
    return _swap_extracted_dir(root, stage_dir, token)


def _atomic_write_and_extract(
    root: Path, write_zip: Callable[[Path], object]
) -> tuple[Path, Path]:
    """原子落盘 project.zip 并通过临时 staging 目录替换 project/，避免并发读截断。"""
    root.mkdir(parents=True, exist_ok=True)
    token = uuid.uuid4().hex
    tmp_zip = root / f".project.{token}.zip.tmp"
    stage_dir = root / f".project.{token}.stage"
    zip_path = root / "project.zip"
    extract_dir = root / "project"
    had_existing = zip_path.exists() or extract_dir.exists()
    stage_dir.mkdir(parents=True, exist_ok=True)
    try:
        write_zip(tmp_zip)
        with zipfile.ZipFile(tmp_zip, "r") as zf:
            safe_extractall(zf, stage_dir)
    except zipfile.BadZipFile:
        tmp_zip.unlink(missing_ok=True)
        shutil.rmtree(stage_dir, ignore_errors=True)
        if not had_existing:
            shutil.rmtree(root, ignore_errors=True)
        raise ValueError(msg.UPLOAD_MUST_ZIP) from None
    except Exception:
        tmp_zip.unlink(missing_ok=True)
        shutil.rmtree(stage_dir, ignore_errors=True)
        if not had_existing:
            shutil.rmtree(root, ignore_errors=True)
        raise

    os.replace(tmp_zip, zip_path)
    project_root = _swap_extracted_dir(root, stage_dir, token)
    return zip_path.resolve(), project_root


class LocalArtifactStore:
    @staticmethod
    def put_zip(artifact_id: str, data: bytes) -> tuple[str, str]:
        root = artifacts_root() / artifact_id
        zip_path, project_root = _atomic_write_and_extract(
            root, lambda p: p.write_bytes(data)
        )
        return str(zip_path), str(project_root)

    @staticmethod
    def put_zip_path(artifact_id: str, source: Path) -> tuple[str, str]:
        root = artifacts_root() / artifact_id
        zip_path, project_root = _atomic_write_and_extract(
            root, lambda p: shutil.copyfile(source, p)
        )
        return str(zip_path), str(project_root)

    @staticmethod
    def resolve_zip_path(stored_uri: str) -> Path:
        root = artifacts_root()
        return resolve_file_under_root(stored_uri, root)

    @staticmethod
    def ensure_extracted(
        artifact_id: str, stored_uri: str, extract_path: str = ""
    ) -> str:
        existing = (extract_path or "").strip()
        if existing and Path(existing).is_dir():
            return str(Path(existing).resolve())
        zip_path = LocalArtifactStore.resolve_zip_path(stored_uri)
        return str(_atomic_extract_zip(zip_path.parent, zip_path))

    @staticmethod
    def delete(artifact_id: str, stored_uri: str) -> None:
        root = artifacts_root() / artifact_id
        if root.is_dir():
            shutil.rmtree(root)
        else:
            try:
                p = resolve_file_under_root(stored_uri, artifacts_root())
            except FileNotFoundError:
                return
            p.unlink(missing_ok=True)


def _entry_size_and_mtime(path: Path) -> tuple[int, float]:
    if path.is_file():
        st = path.stat()
        return st.st_size, st.st_mtime
    total = 0
    latest = path.stat().st_mtime
    for child in path.rglob("*"):
        if child.is_file():
            try:
                st = child.stat()
            except OSError:
                continue
            total += st.st_size
            if st.st_mtime > latest:
                latest = st.st_mtime
    return total, latest


def evict_s3_cache(
    cache_dir: Path,
    *,
    max_mb: int | None = None,
    preserve_name: str = "",
) -> int:
    """按 mtime（最久未用优先）淘汰 ``_s3_cache`` 子项，直至总字节不超过上限。"""
    limit_mb = s3_cache_max_mb() if max_mb is None else max(0, int(max_mb))
    if limit_mb <= 0 or not cache_dir.is_dir():
        return 0
    max_bytes = limit_mb * 1024 * 1024
    entries: list[tuple[float, str, Path, int]] = []
    total_bytes = 0
    for entry in cache_dir.iterdir():
        try:
            size, mtime = _entry_size_and_mtime(entry)
        except OSError:
            continue
        total_bytes += size
        entries.append((mtime, entry.name, entry, size))
    if total_bytes <= max_bytes:
        return 0
    entries.sort(key=lambda item: (item[0], item[1]))
    evicted = 0
    for _mtime, name, entry, size in entries:
        if total_bytes <= max_bytes:
            break
        if preserve_name and name == preserve_name:
            continue
        if entry.is_dir():
            shutil.rmtree(entry, ignore_errors=True)
        else:
            entry.unlink(missing_ok=True)
        total_bytes = max(0, total_bytes - size)
        evicted += 1
    return evicted


def _s3_client_kwargs() -> dict[str, str]:
    kwargs: dict[str, str] = {}
    endpoint = s3_endpoint_url()
    if endpoint:
        kwargs["endpoint_url"] = endpoint
    region = s3_region()
    if region:
        kwargs["region_name"] = region
    return kwargs


class S3ArtifactStore:
    def __init__(self) -> None:
        try:
            # noinspection PyPackageRequirements
            import boto3
        except ImportError as exc:
            raise RuntimeError(
                "S3 storage requires boto3: pip install boto3"
            ) from exc
        bucket = s3_bucket()
        if not bucket:
            raise RuntimeError(msg.S3_BUCKET_REQUIRED)
        self._bucket = bucket
        self._prefix = s3_prefix()
        self._s3 = boto3.client("s3", **_s3_client_kwargs())
        self._cache = artifacts_root() / "_s3_cache"
        self._cache.mkdir(parents=True, exist_ok=True)

    def _key(self, artifact_id: str) -> str:
        return f"{self._prefix}{artifact_id}/project.zip"

    def put_zip(self, artifact_id: str, data: bytes) -> tuple[str, str]:
        key = self._key(artifact_id)
        # 先在本地校验并通过临时目录原子解压，确认合法 zip 后再上传 S3
        local_root = self._cache / artifact_id
        had_existing = local_root.exists()
        _zip_path, project_root = _atomic_write_and_extract(
            local_root, lambda p: p.write_bytes(data)
        )
        try:
            self._s3.put_object(
                Bucket=self._bucket,
                Key=key,
                Body=data,
                ContentType="application/zip",
            )
        except Exception:
            if not had_existing:
                shutil.rmtree(local_root, ignore_errors=True)
            raise
        evict_s3_cache(self._cache, preserve_name=artifact_id)
        uri = f"s3://{self._bucket}/{key}"
        return uri, str(project_root)

    def put_zip_path(self, artifact_id: str, source: Path) -> tuple[str, str]:
        key = self._key(artifact_id)
        local_root = self._cache / artifact_id
        had_existing = local_root.exists()
        zip_path, project_root = _atomic_write_and_extract(
            local_root, lambda p: shutil.copyfile(source, p)
        )
        try:
            self._s3.upload_file(
                str(zip_path),
                self._bucket,
                key,
                ExtraArgs={"ContentType": "application/zip"},
            )
        except Exception:
            if not had_existing:
                shutil.rmtree(local_root, ignore_errors=True)
            raise
        evict_s3_cache(self._cache, preserve_name=artifact_id)
        return f"s3://{self._bucket}/{key}", str(project_root)

    def resolve_zip_path(self, stored_uri: str) -> Path:
        root = artifacts_root()
        if not stored_uri.startswith("s3://"):
            return resolve_file_under_root(stored_uri, root)
        # s3://bucket/key
        rest = stored_uri[5:]
        bucket, _, key = rest.partition("/")
        aid = key.split("/")[0] if "/" in key else "obj"
        # try cache by artifact id segment
        parts = key.split("/")
        artifact_id = parts[-2] if len(parts) >= 2 else aid
        cached = self._cache / artifact_id / "project.zip"
        if cached.is_file():
            try:
                os.utime(cached, None)
            except OSError:
                pass
            return resolve_file_under_root(str(cached), root)
        cached.parent.mkdir(parents=True, exist_ok=True)
        tmp_zip = cached.parent / f".project.{uuid.uuid4().hex}.zip.tmp"
        try:
            self._s3.download_file(bucket, key, str(tmp_zip))
            os.replace(tmp_zip, cached)
        except Exception:
            tmp_zip.unlink(missing_ok=True)
            raise
        evict_s3_cache(self._cache, preserve_name=artifact_id)
        return resolve_file_under_root(str(cached), root)

    def ensure_extracted(
        self, artifact_id: str, stored_uri: str, extract_path: str = ""
    ) -> str:
        existing = (extract_path or "").strip()
        if existing and Path(existing).is_dir():
            try:
                os.utime(existing, None)
            except OSError:
                pass
            return str(Path(existing).resolve())
        zip_path = self.resolve_zip_path(stored_uri)
        project_root = _atomic_extract_zip(zip_path.parent, zip_path)
        evict_s3_cache(self._cache, preserve_name=artifact_id)
        return str(project_root)

    def delete(self, artifact_id: str, stored_uri: str) -> None:
        """删除远端对象与本地缓存；对象不存在时忽略。"""
        bucket, key = self._bucket, self._key(artifact_id)
        if (stored_uri or "").startswith("s3://"):
            rest = stored_uri[5:]
            b, _, k = rest.partition("/")
            if b and k:
                bucket, key = b, k
        self._s3.delete_object(Bucket=bucket, Key=key)
        local_root = self._cache / artifact_id
        if local_root.is_dir():
            shutil.rmtree(local_root)


def _detect_project_root(extract_dir: Path) -> Path:
    children = [p for p in extract_dir.iterdir() if not p.name.startswith(".")]
    if len(children) == 1 and children[0].is_dir():
        return children[0]
    return extract_dir


_store: ArtifactStore | None = None


def get_artifact_store() -> ArtifactStore:
    global _store
    if _store is not None:
        return _store
    if storage_backend() == "s3":
        _store = S3ArtifactStore()
    else:
        _store = LocalArtifactStore()
    return _store


def reset_artifact_store() -> None:
    global _store
    _store = None
