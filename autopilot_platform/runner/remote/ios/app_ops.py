"""iOS App 列表、安装、卸载、启动与终止。"""

from __future__ import annotations

import base64
import os
import re
import subprocess
import tempfile
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from autopilot_platform.ap.mobile.ios_bootstrap import resolve_go_ios

ReplyFn = Callable[[dict[str, Any]], None]
_MAX_TRANSFER_BYTES = 1024 * 1024 * 1024
_IOS_BUNDLE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
_guard = threading.RLock()


def require_ios_bundle_id(bundle_id: str) -> str:
    value = str(bundle_id or "").strip()
    if not value or value.startswith("-") or not _IOS_BUNDLE_ID_RE.fullmatch(value):
        raise ValueError(f"非法 iOS bundle_id: {value[:80]!r}")
    return value


@dataclass(slots=True)
class IosInstallTransfer:
    transfer_id: str
    fp: Any
    local_path: str
    sequence: int = 0
    total: int = 0
    received: int = 0
    session_id: str = ""

    def __getitem__(self, index: int) -> Any:
        return (self.fp, self.local_path, self.sequence, self.total)[index]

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


_installs: dict[str, IosInstallTransfer] = {}


def _install_key(session_id: str, transfer_id: str) -> str:
    return f"{session_id}:{transfer_id}" if session_id else transfer_id


def _win_no_window_kwargs() -> dict[str, Any]:
    if os.name == "nt":
        flag = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        return {"creationflags": int(flag)}
    return {}


def _run(udid: str, args: list[str], timeout: int = 300) -> str:
    executable = resolve_go_ios()
    if executable is None:
        raise RuntimeError("未找到 go-ios")
    completed = subprocess.run(
        [str(executable), "--udid", udid, *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        **_win_no_window_kwargs(),
    )
    output = (completed.stdout or completed.stderr or "").strip()
    if completed.returncode != 0:
        raise RuntimeError(output or f"go-ios exit {completed.returncode}")
    return output


def list_apps(
    udid: str,
    system: bool = False,
    *,
    filesharing: bool = False,
) -> dict[str, Any]:
    args = ["apps"]
    if system:
        args.append("--system")
    if filesharing:
        args.append("--filesharing")
    args.append("--list")
    output = _run(udid, args, 60)
    apps: list[dict[str, Any]] = []
    for raw in output.splitlines():
        line = raw.strip()
        if not line or line.startswith("{"):
            continue
        parts = line.split()
        bundle_id = parts[0]
        if len(parts) >= 3:
            version, name = parts[-1], " ".join(parts[1:-1])
        elif len(parts) == 2:
            version, name = "", parts[1]
        else:
            version, name = "", bundle_id
        apps.append(
            {
                "package": bundle_id,
                "bundle_id": bundle_id,
                "name": name or bundle_id,
                "version_name": version,
                "system": system,
                "export_supported": False,
            }
        )
    return {"ok": True, "packages": apps, "count": len(apps)}


def uninstall(udid: str, bundle_id: str) -> dict[str, Any]:
    clean = require_ios_bundle_id(bundle_id)
    _run(udid, ["uninstall", clean], 120)
    return {"ok": True, "action": "uninstall", "package": clean}


def launch(wda: Any, bundle_id: str) -> dict[str, Any]:
    clean = require_ios_bundle_id(bundle_id)
    wda.launch_app(clean)
    return {"ok": True, "action": "launch", "package": clean}


def stop(wda: Any, bundle_id: str) -> dict[str, Any]:
    clean = require_ios_bundle_id(bundle_id)
    wda.terminate_app(clean)
    return {"ok": True, "action": "stop", "package": clean}


def begin_install(
    event: dict[str, Any], reply: ReplyFn, *, session_id: str = ""
) -> None:
    transfer_id = str(event.get("id") or "")
    name = os.path.basename(str(event.get("name") or ""))
    total = int(event.get("size") or 0)
    if not transfer_id or not name.lower().endswith(".ipa"):
        raise ValueError("iOS 安装仅接受 IPA")
    if total < 0 or total > _MAX_TRANSFER_BYTES:
        raise ValueError("文件大小超过远控传输上限")
    key = _install_key(session_id, transfer_id)
    with _guard:
        if key in _installs:
            raise ValueError("重复 install transfer id")
        tmp = tempfile.NamedTemporaryFile(
            prefix="autopilot_ios_install_",
            suffix=".ipa",
            delete=False,
            mode="wb",
        )
        _installs[key] = IosInstallTransfer(
            transfer_id=transfer_id,
            fp=tmp,
            local_path=tmp.name,
            sequence=0,
            total=total,
            received=0,
            session_id=session_id,
        )
    reply({"t": "app.install.ready", "id": transfer_id})


def install_chunk(
    event: dict[str, Any], reply: ReplyFn, *, session_id: str = ""
) -> None:
    transfer_id = str(event.get("id") or "")
    key = _install_key(session_id, transfer_id)
    with _guard:
        state = _installs.get(key)
        if state is None:
            raise LookupError("未知 install transfer")
        got = int(event.get("seq", -1))
        if got != state.sequence:
            raise ValueError(f"分块乱序 seq={got}, expected={state.sequence}")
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
            "t": "app.install.progress",
            "id": transfer_id,
            "received": received,
            "total": total,
        }
    )


def end_install(
    udid: str,
    event: dict[str, Any],
    reply: ReplyFn,
    *,
    session_id: str = "",
) -> None:
    transfer_id = str(event.get("id") or "")
    key = _install_key(session_id, transfer_id)
    with _guard:
        state = _installs.pop(key, None)
    if state is None:
        raise LookupError("未知 install transfer")
    state.close()
    try:
        if state.total and Path(state.local_path).stat().st_size != state.total:
            raise ValueError("IPA 文件不完整")
        _run(udid, ["install", f"--path={state.local_path}"], 600)
        reply({"t": "app.install.done", "id": transfer_id, "ok": True})
    finally:
        state.cleanup()


def cancel_install(
    event: dict[str, Any], reply: ReplyFn, *, session_id: str = ""
) -> None:
    transfer_id = str(event.get("id") or "")
    key = _install_key(session_id, transfer_id)
    with _guard:
        state = _installs.pop(key, None)
    if state is not None:
        state.cleanup()
    reply({"t": "app.install.cancelled", "id": transfer_id})


def cleanup_pending_installs(session_id: str = "") -> None:
    """远控会话结束时清掉未完成的 IPA 分块临时文件。"""
    with _guard:
        if not session_id:
            pending = list(_installs.values())
            _installs.clear()
        else:
            keys = [
                key
                for key, item in _installs.items()
                if item.session_id == session_id
            ]
            pending = [_installs.pop(key) for key in keys]
    for state in pending:
        state.cleanup()
