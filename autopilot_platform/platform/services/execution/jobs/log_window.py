"""Bounded job logs with persistent byte offsets. Existing plain-text logs start at zero."""
from __future__ import annotations

import os
import tempfile
import zlib
from contextlib import contextmanager
from pathlib import Path
from typing import BinaryIO

from ....core import api_messages as msg
from ....core.settings import job_logs_root


_PREFIX = b"# AutoPilot job-log offset "
_HEADER_SIZE = len(_PREFIX) + 20 + 1


def job_log_path(job_id: str) -> Path:
    safe = "".join(c if c.isalnum() or c in "-_" else "_" for c in (job_id or ""))[:80]
    if not safe:
        raise ValueError(msg.JOB_INVALID_ID)
    return job_logs_root() / f"{safe}.log"


@contextmanager
def _log_lock(path: Path):
    # Use a bounded set of stable lock files. Readers and writers can be in separate workers.
    slot = zlib.crc32(path.name.encode()) % 64
    with (path.parent / f".log-lock-{slot:02d}").open("a+b") as lock:
        lock.seek(0)
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(lock.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        yield  # Closing the descriptor releases the lock, including on exceptions.


def _read_base(stream: BinaryIO) -> int:
    header = stream.read(_HEADER_SIZE)
    digits = header[len(_PREFIX):-1]
    if header.startswith(_PREFIX) and len(digits) == 20 and digits.isdigit() and header.endswith(b"\n"):
        return int(digits)
    stream.seek(0)
    return 0


def append_job_log(job_id: str, text: str, *, replace: bool = False, max_bytes: int = 2_000_000) -> dict:
    data = str(text).encode("utf-8", errors="replace")
    if not data and not replace:
        return {"job_id": job_id, "bytes": 0, "stored": False}
    if max_bytes < 1:
        raise ValueError("max_bytes must be positive")
    path = job_log_path(job_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    with _log_lock(path):
        base = 0
        if path.is_file():
            with path.open("rb") as previous:
                base = _read_base(previous)
                if replace:
                    # Leave one cursor position between generations, even for an empty replacement.
                    base += os.fstat(previous.fileno()).st_size - previous.tell() + 1
                else:
                    data = previous.read() + data
        end = base + len(data)
        if len(data) > max_bytes:
            data = data[-max_bytes:]
            while data and data[0] & 0xC0 == 0x80:
                data = data[1:]
        temp = tempfile.NamedTemporaryFile(dir=path.parent, delete=False)
        try:
            with temp:
                temp.write(_PREFIX + f"{end - len(data):020d}\n".encode("ascii"))
                temp.write(data)
            os.replace(temp.name, path)
        finally:
            Path(temp.name).unlink(missing_ok=True)
    return {"job_id": job_id, "bytes": len(data), "stored": True}


def read_job_log(job_id: str, *, tail: int = 0) -> tuple[str, dict]:
    path = job_log_path(job_id)
    if not path.is_file():
        raise FileNotFoundError("job log not found")
    with _log_lock(path), path.open("rb") as stream:
        base = _read_base(stream)
        size = os.fstat(stream.fileno()).st_size - stream.tell()
        meta = {"job_id": job_id, "bytes": size, "offset": base + size, "path": str(path)}
        if 0 < tail < size:
            stream.seek(-tail, os.SEEK_END)
            meta["tailed"] = True
        return stream.read().decode("utf-8", errors="replace"), meta


def read_job_log_event(job_id: str, offset: int) -> tuple[str, int, int, bool]:
    """Return text, first byte, next cursor, and whether the viewer must replace its window."""
    path = job_log_path(job_id)
    if not path.is_file():
        return "", offset, offset, False
    try:
        with _log_lock(path), path.open("rb") as stream:
            base = _read_base(stream)
            physical_start = stream.tell()
            end = base + os.fstat(stream.fileno()).st_size - physical_start
            reset = not base <= offset <= end
            start = base if reset else offset
            stream.seek(physical_start + start - base)
            return stream.read().decode("utf-8", errors="replace"), start, end, reset
    except FileNotFoundError:
        return "", offset, offset, False


def read_job_log_since(job_id: str, offset: int) -> tuple[str, int]:
    text, _, end, _ = read_job_log_event(job_id, max(0, offset))
    return text, end


def remove_job_log(job_id: str) -> bool:
    path = job_log_path(job_id)
    if not path.is_file():
        return False
    with _log_lock(path):
        try:
            path.unlink()
        except FileNotFoundError:
            return False
        return True
