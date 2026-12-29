"""UploadFile 分块落临时文件，统一实施请求体大小上限。"""

from __future__ import annotations

import asyncio
import os
import tempfile
from pathlib import Path


class UploadTooLarge(ValueError):
    pass


async def spool_upload(file, *, max_bytes: int, chunk_size: int = 1024 * 1024) -> tuple[Path, int]:
    fd, raw_path = await asyncio.to_thread(tempfile.mkstemp, prefix="mc-upload-", suffix=".tmp")
    path = Path(raw_path)
    size = 0
    try:
        with os.fdopen(fd, "wb") as output:
            while True:
                chunk = await file.read(chunk_size)
                if not chunk:
                    break
                size += len(chunk)
                if 0 < max_bytes < size:
                    raise UploadTooLarge(f"文件过大：上限 {max(1, max_bytes // (1024 * 1024))} MB")
                await asyncio.to_thread(output.write, chunk)
        if size <= 0:
            raise ValueError("上传文件为空。")
        return path, size
    except BaseException:
        await asyncio.to_thread(path.unlink, True)
        raise


async def read_upload_bounded(
    file,
    *,
    max_bytes: int,
    chunk_size: int = 1024 * 1024,
    allow_empty: bool = False,
) -> bytes:
    """分块读取 UploadFile 到内存并强制字节上限，防止大文件撑爆内存。"""
    buf = bytearray()
    while True:
        chunk = await file.read(chunk_size)
        if not chunk:
            break
        buf.extend(chunk)
        if 0 < max_bytes < len(buf):
            raise UploadTooLarge(f"文件过大：上限 {max(1, max_bytes // (1024 * 1024))} MB")
    if not allow_empty and len(buf) <= 0:
        raise ValueError("上传文件为空。")
    return bytes(buf)
