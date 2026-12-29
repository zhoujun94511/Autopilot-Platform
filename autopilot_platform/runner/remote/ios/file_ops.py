"""iOS AFC / App Documents 文件操作（go-ios fsync）。"""

from __future__ import annotations

import asyncio
import base64
import inspect
import os
import tempfile
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from autopilot_platform.ap.mobile.ios_bootstrap import resolve_go_ios
from autopilot_platform.ap.runtime.subproc import run as hidden_run

ReplyFn = Callable[[dict[str, Any]], None]
_MAX_TRANSFER_BYTES = 1024 * 1024 * 1024
_MAX_PULL_BYTES = 256 * 1024 * 1024
_guard = threading.RLock()


@dataclass(slots=True)
class IosUploadTransfer:
    transfer_id: str
    fp: Any
    local_path: str
    remote: str
    app: str
    sequence: int = 0
    total: int = 0
    received: int = 0
    session_id: str = ""

    def close(self) -> None:
        if self.fp is not None:
            try:
                self.fp.close()
            except OSError:
                pass

    def cleanup(self) -> None:
        self.close()
        if self.local_path:
            try:
                os.unlink(self.local_path)
            except OSError:
                pass


_uploads: dict[str, IosUploadTransfer] = {}


def _upload_key(session_id: str, transfer_id: str) -> str:
    return f"{session_id}:{transfer_id}" if session_id else transfer_id


def cleanup_uploads(session_id: str = "") -> None:
    """远控会话结束时清理未完成的 iOS 分片上传临时文件（绝不触碰 entry.remote）。"""
    with _guard:
        if not session_id:
            items = list(_uploads.values())
            _uploads.clear()
        else:
            keys = [
                key
                for key, item in _uploads.items()
                if item.session_id == session_id
            ]
            items = [_uploads.pop(key) for key in keys]
    for item in items:
        item.cleanup()


def afc_src_candidates(path: str, app: str = "") -> list[str]:
    """go-ios AFC Stat 对无前导 ``/`` 的路径常报 error code 8（OBJECT_NOT_FOUND）。

    媒体根与 Flask 一致：``DCIM/...`` 与 ``/DCIM/...`` 都试。
    ``--app`` 沙箱必须从 ``/Documents`` 起（go-ios house_arrest VendDocuments）。
    """
    raw = (path or "").strip().replace("\\", "/")
    while raw.startswith("./"):
        raw = raw[2:]
    if not raw or raw in {".", "/"}:
        return ["/Documents"] if app else ["/"]
    out: list[str] = []

    def add(item: str) -> None:
        text = (item or "").strip()
        if text and text not in out:
            out.append(text)

    add(raw)
    if raw.startswith("/"):
        add(raw.lstrip("/") or "/")
    else:
        add("/" + raw)
    if app:
        rest = raw[len("/Documents") :] if raw.startswith("/Documents") else raw
        if rest.startswith("Documents"):
            rest = rest[len("Documents") :]
        rest = rest.lstrip("/")
        add("/Documents" + (f"/{rest}" if rest else ""))
        add("Documents" + (f"/{rest}" if rest else ""))
    return out


def _run(udid: str, args: list[str], timeout: int = 300) -> str:
    executable = resolve_go_ios()
    if executable is None:
        raise RuntimeError("未找到 go-ios，无法执行 iOS 文件操作")
    completed = hidden_run(
        [str(executable), "--udid", udid, *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )
    output = (completed.stdout or completed.stderr or "").strip()
    if completed.returncode != 0:
        raise RuntimeError(output or f"go-ios exit {completed.returncode}")
    return output


def _fsync(app: str) -> list[str]:
    if app:
        from .app_ops import require_ios_bundle_id

        app = require_ios_bundle_id(app)
    return ["fsync", *([f"--app={app}"] if app else [])]


def tree(udid: str, path: str = ".", app: str = "") -> dict[str, Any]:
    candidates = afc_src_candidates(path, app)
    last_error = ""
    for candidate in candidates:
        try:
            output = _run(udid, [*_fsync(app), "tree", f"--path={candidate}"], 60)
            return {"ok": True, "path": path, "app": app or None, "tree": output}
        except RuntimeError as exc:
            last_error = str(exc)
            if "error code: 8" not in last_error.lower() and "object not found" not in last_error.lower():
                raise
    raise RuntimeError(last_error or f"fsync tree 失败：{candidates[0] if candidates else path}")


def mkdir(udid: str, path: str, app: str = "") -> dict[str, Any]:
    target = (path or "").strip()
    if not target or target in {".", "/"}:
        raise ValueError("无效目录路径")
    _run(udid, [*_fsync(app), "mkdir", f"--path={target}"], 60)
    return {"ok": True, "path": target, "app": app or None}


def delete(udid: str, path: str, *, recursive: bool = False, app: str = "") -> dict[str, Any]:
    target = (path or "").strip()
    if not target or target in {".", "/"}:
        raise ValueError("不能删除根路径")
    args = [*_fsync(app), "rm"]
    if recursive:
        args.append("--r")
    args.append(f"--path={target}")
    _run(udid, args, 120)
    return {"ok": True, "path": target, "app": app or None}


_RENAME_MAX_BYTES = 32 * 1024 * 1024


def _pull_bytes(udid: str, path: str, app: str = "") -> bytes:
    chunks = pull(udid, path, app)
    data = b"".join(base64.b64decode(chunk) for chunk in chunks)
    if len(data) > _RENAME_MAX_BYTES:
        raise ValueError(
            f"文件超过 iOS 重命名上限 {_RENAME_MAX_BYTES} bytes，请先下载再上传"
        )
    return data


def rename(udid: str, src: str, dst: str, app: str = "") -> dict[str, Any]:
    source = (src or "").strip()
    target = (dst or "").strip()
    if not source or not target:
        raise ValueError("rename 缺少 src/dst")
    if source.endswith("/") or target.endswith("/"):
        raise ValueError("iOS 暂不支持目录重命名")
    if set(afc_src_candidates(source, app)) & set(afc_src_candidates(target, app)):
        return {
            "ok": True,
            "noop": True,
            "path": target,
            "src": source,
            "app": app or None,
        }
    payload = _pull_bytes(udid, source, app)
    with tempfile.NamedTemporaryFile(
        prefix="autopilot_ios_rename_",
        suffix=Path(source).suffix,
        delete=False,
        mode="wb",
    ) as tmp:
        tmp.write(payload)
        tmp_path = tmp.name
    try:
        _run(
            udid,
            [
                *_fsync(app),
                "push",
                f"--srcPath={tmp_path}",
                f"--dstPath={target}",
            ],
            300,
        )
        _run(udid, [*_fsync(app), "rm", f"--path={source}"], 60)
    finally:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
    return {"ok": True, "path": target, "src": source, "app": app or None}


def _pulled_file(temp_dir: str, src_path: str) -> Path:
    name = os.path.basename(src_path.rstrip("/")) or "download"
    local = Path(temp_dir) / name
    if local.is_file():
        return local
    found = [item for item in Path(temp_dir).rglob("*") if item.is_file()]
    if len(found) == 1:
        return found[0]
    raise FileNotFoundError(src_path)


def _chunk_bytes(data: bytes) -> list[str]:
    size = 48 * 1024
    if not data:
        return [""]
    return [
        base64.b64encode(data[offset : offset + size]).decode("ascii")
        for offset in range(0, len(data), size)
    ]


async def _await_maybe(value: Any) -> Any:
    if inspect.isawaitable(value):
        return await value
    return value


def _to_afc_bytes(payload: Any) -> bytes:
    if payload is None:
        return b""
    if isinstance(payload, memoryview):
        return payload.tobytes()
    if isinstance(payload, (bytes, bytearray)):
        return bytes(payload)
    raise TypeError(f"AFC 内容类型无法读取：{type(payload)!r}")


def _open_afc_service(lockdown: Any, app: str) -> Any:
    """用 getattr 避开 pymobiledevice3 构造函数桩与实际签名不一致。"""
    if app:
        from pymobiledevice3.services import house_arrest

        cls = getattr(house_arrest, "HouseArrestService")
        try:
            return cls(lockdown, str(app), True)
        except TypeError:
            return cls(lockdown, str(app))
    from pymobiledevice3.services import afc

    return getattr(afc, "AfcService")(lockdown)


async def _afc_read_from_lockdown(lockdown: Any, path: str, app: str) -> bytes:
    service = _open_afc_service(lockdown, app)
    last_error: BaseException | None = None
    try:
        for candidate in afc_src_candidates(path, app):
            try:
                stat_fn = getattr(service, "stat", None)
                if callable(stat_fn):
                    info = await _await_maybe(stat_fn(candidate))
                    if isinstance(info, dict):
                        st_size = int(info.get("st_size") or 0)
                        if st_size > _MAX_PULL_BYTES:
                            raise ValueError(
                                f"文件超过远控拉取上限 {_MAX_PULL_BYTES} bytes"
                            )
                getter = getattr(service, "get_file_contents")
                payload = await _await_maybe(getter(candidate))
            except ValueError:
                raise
            except Exception as exc:  # noqa: BLE001
                last_error = exc
                continue
            if payload is None:
                last_error = RuntimeError(f"afc missing: {candidate}")
                continue
            data = _to_afc_bytes(payload)
            if len(data) > _MAX_PULL_BYTES:
                raise ValueError(f"文件超过远控拉取上限 {_MAX_PULL_BYTES} bytes")
            return data
        raise RuntimeError(str(last_error) if last_error else f"afc missing {path}")
    finally:
        closer = getattr(service, "close", None)
        if callable(closer):
            await _await_maybe(closer())


def _pull_via_pmd3(udid: str, path: str, app: str = "") -> bytes:
    """Windows 上 go-ios 常把 AFC 路径 Clean 成反斜杠，Stat 报 error 8；改走 pymobiledevice3。"""
    from pymobiledevice3.lockdown import create_using_usbmux

    async def _read() -> bytes:
        created = await _await_maybe(create_using_usbmux(serial=udid or None))
        if hasattr(created, "__aenter__"):
            async with created as lockdown:
                return await _afc_read_from_lockdown(lockdown, path, app)
        return await _afc_read_from_lockdown(created, path, app)

    return asyncio.run(_read())


def pull(udid: str, path: str, app: str = "") -> list[str]:
    last_error = ""
    data = b""
    pulled_ok = False
    with tempfile.TemporaryDirectory(prefix="autopilot_ios_pull_") as temp_dir:
        for index, candidate in enumerate(afc_src_candidates(path, app)):
            attempt = Path(temp_dir) / str(index)
            attempt.mkdir()
            try:
                _run(
                    udid,
                    [
                        *_fsync(app),
                        "pull",
                        f"--srcPath={candidate}",
                        f"--dstPath={str(attempt)}",
                    ],
                )
                local_file = _pulled_file(str(attempt), candidate)
                if not local_file.is_file():
                    raise FileNotFoundError(candidate)
                file_size = local_file.stat().st_size
                if file_size > _MAX_PULL_BYTES:
                    raise ValueError(
                        f"文件大小 ({file_size} bytes) 超过远控拉取上限 {_MAX_PULL_BYTES} bytes"
                    )
                data = local_file.read_bytes()
                pulled_ok = True
                break
            except ValueError:
                raise
            except (RuntimeError, FileNotFoundError) as exc:
                last_error = str(exc)
                continue
        else:
            try:
                data = _pull_via_pmd3(udid, path, app)
                if len(data) > _MAX_PULL_BYTES:
                    raise ValueError(
                        f"文件大小 ({len(data)} bytes) 超过远控拉取上限 {_MAX_PULL_BYTES} bytes"
                    )
                pulled_ok = True
            except ValueError:
                raise
            except Exception as exc:  # noqa: BLE001
                hint = last_error or str(exc)
                raise RuntimeError(
                    f"iOS 拉取失败（AFC）：{hint}。若是相册图，可能尚未本机下载（iCloud 占位）。"
                ) from exc
    if not pulled_ok:
        raise RuntimeError(
            f"iOS 拉取失败（AFC）：{last_error or path}。若是相册图，可能尚未本机下载（iCloud 占位）。"
        )
    return _chunk_bytes(data)


def begin_upload(
    event: dict[str, Any], reply: ReplyFn, *, session_id: str = ""
) -> None:
    transfer_id = str(event.get("id") or "")
    name = os.path.basename(str(event.get("name") or ""))
    if not transfer_id or not name:
        raise ValueError("file.push 缺少 id/name")
    size = int(event.get("size") or 0)
    if size < 0 or size > _MAX_TRANSFER_BYTES:
        raise ValueError("文件大小超过远控传输上限")
    app = str(event.get("app") or "").strip()
    if app:
        from .app_ops import require_ios_bundle_id

        app = require_ios_bundle_id(app)
    key = _upload_key(session_id, transfer_id)
    with _guard:
        if key in _uploads:
            raise ValueError("重复 transfer id")
        tmp = tempfile.NamedTemporaryFile(
            prefix="autopilot_ios_push_",
            suffix=Path(name).suffix,
            delete=False,
            mode="wb",
        )
        _uploads[key] = IosUploadTransfer(
            transfer_id=transfer_id,
            fp=tmp,
            local_path=tmp.name,
            remote=str(event.get("remote") or name),
            app=app,
            sequence=0,
            total=size,
            received=0,
            session_id=session_id,
        )
    reply({"t": "file.ready", "id": transfer_id})


def upload_chunk(
    event: dict[str, Any], reply: ReplyFn, *, session_id: str = ""
) -> None:
    transfer_id = str(event.get("id") or "")
    key = _upload_key(session_id, transfer_id)
    with _guard:
        state = _uploads.get(key)
        if state is None:
            raise LookupError("未知 transfer")
        got_sequence = int(event.get("seq", -1))
        if got_sequence != state.sequence:
            raise ValueError(
                f"分块乱序 seq={got_sequence}, expected={state.sequence}"
            )
        data = base64.b64decode(str(event.get("data") or ""), validate=False)
        next_received = state.received + len(data)
        if next_received > _MAX_TRANSFER_BYTES:
            raise ValueError("文件大小超过远控传输上限")
        if state.total > 0 and next_received > state.total:
            raise ValueError("收到的数据超过声明大小")
        state.fp.write(data)
        state.fp.flush()
        state.received = next_received
        state.sequence += 1
        received, total = state.received, state.total
    reply(
        {
            "t": "file.progress",
            "id": transfer_id,
            "received": received,
            "total": total,
        }
    )


def end_upload(
    udid: str,
    event: dict[str, Any],
    reply: ReplyFn,
    *,
    session_id: str = "",
) -> None:
    transfer_id = str(event.get("id") or "")
    key = _upload_key(session_id, transfer_id)
    with _guard:
        state = _uploads.pop(key, None)
    if state is None:
        raise LookupError("未知 transfer")
    state.close()
    try:
        if state.total and os.path.getsize(state.local_path) != state.total:
            raise ValueError("文件不完整")
        _run(
            udid,
            [
                *_fsync(state.app),
                "push",
                f"--srcPath={state.local_path}",
                f"--dstPath={state.remote}",
            ],
            600,
        )
        reply(
            {
                "t": "file.done",
                "id": transfer_id,
                "action": "push",
                "remote_path": state.remote,
            }
        )
    except (OSError, RuntimeError, ValueError, LookupError) as exc:
        reply(
            {
                "t": "file.error",
                "id": transfer_id,
                "error_code": "io_error",
                "error": str(exc),
            }
        )
    finally:
        state.cleanup()


def cancel_upload(
    event: dict[str, Any], reply: ReplyFn, *, session_id: str = ""
) -> None:
    transfer_id = str(event.get("id") or "")
    key = _upload_key(session_id, transfer_id)
    with _guard:
        state = _uploads.pop(key, None)
    if state is not None:
        state.cleanup()
    reply({"t": "file.cancelled", "id": transfer_id})
