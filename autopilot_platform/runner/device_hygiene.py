"""任务间设备洁净室复位（Between-Job Device Clean-Room Reset）。

默认关闭（``MC_RUNNER_DEVICE_CLEANROOM=0``），显式开启后在单次 Job 结束的
``finally:`` 阶段以 best-effort 方式清理设备残留状态：
- Android：有界超时执行 ``pm clear``（可选）、``uninstall``（可选）、恢复自动旋转、回桌面。
- iOS：结构化 no-op / home 占位钩子（永不抛异常、不掩盖任务结果）。
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from typing import Any, Callable

_UDID_RE = re.compile(r"^[A-Za-z0-9._:@-]{1,128}$")
_ANDROID_PKG_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]*(?:\.[A-Za-z][A-Za-z0-9_]*)+$")

_TRUTHY = {"1", "true", "yes", "on"}
_FALSY = {"0", "false", "no", "off"}


def _env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name, "").strip().lower()
    if raw in _TRUTHY:
        return True
    if raw in _FALSY:
        return False
    return default


def _env_timeout_s(name: str = "MC_RUNNER_CLEANROOM_TIMEOUT_S", default: float = 15.0) -> float:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        val = float(raw)
    except ValueError:
        return default
    if val < 1.0:
        return 1.0
    if val > 120.0:
        return 120.0
    return val


def is_valid_udid(udid: str) -> bool:
    val = (udid or "").strip()
    return bool(val) and not val.startswith("-") and bool(_UDID_RE.fullmatch(val))


def is_valid_android_package(package_name: str) -> bool:
    val = (package_name or "").strip()
    return bool(val) and bool(_ANDROID_PKG_RE.fullmatch(val))


def _emit_log(log_fn: Callable[[str], Any] | None, msg: str) -> None:
    if not callable(log_fn):
        return
    try:
        log_fn(msg)
    except Exception:  # noqa: BLE001
        pass


def _run_adb_cmd(cmd: list[str], *, action: str, timeout_s: float) -> dict[str, Any]:
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout_s,
            check=False,
            shell=False,
        )
        ok = proc.returncode == 0
        detail = (proc.stdout or proc.stderr or "").strip()[:300]
        return {
            "action": action,
            "ok": ok,
            "returncode": proc.returncode,
            "detail": detail,
        }
    except subprocess.TimeoutExpired:
        return {
            "action": action,
            "ok": False,
            "error": f"timeout after {timeout_s:.1f}s",
        }
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        return {
            "action": action,
            "ok": False,
            "error": str(exc)[:300],
        }


def _clean_android_device(
    udid: str,
    *,
    package_name: str,
    clear_data: bool,
    uninstall_app: bool,
    timeout_s: float,
    log_fn: Callable[[str], Any] | None,
) -> dict[str, Any]:
    actions: list[dict[str, Any]] = []
    adb_bin = shutil.which("adb") or "adb"
    pkg = (package_name or "").strip()

    if pkg:
        if not is_valid_android_package(pkg):
            _emit_log(
                log_fn,
                f"[runner] WARN cleanroom skip invalid package_name={pkg!r} udid={udid}",
            )
            actions.append({
                "action": "validate_package",
                "ok": False,
                "skipped": True,
                "reason": "invalid_package_name",
            })
        else:
            if clear_data:
                actions.append(
                    _run_adb_cmd(
                        [adb_bin, "-s", udid, "shell", "pm", "clear", pkg],
                        action="pm_clear",
                        timeout_s=timeout_s,
                    )
                )
            if uninstall_app:
                actions.append(
                    _run_adb_cmd(
                        [adb_bin, "-s", udid, "uninstall", pkg],
                        action="uninstall",
                        timeout_s=timeout_s,
                    )
                )

    actions.append(
        _run_adb_cmd(
            [
                adb_bin,
                "-s",
                udid,
                "shell",
                "settings",
                "put",
                "system",
                "accelerometer_rotation",
                "1",
            ],
            action="restore_rotation",
            timeout_s=timeout_s,
        )
    )
    actions.append(
        _run_adb_cmd(
            [adb_bin, "-s", udid, "shell", "input", "keyevent", "KEYCODE_HOME"],
            action="keyevent_home",
            timeout_s=timeout_s,
        )
    )

    executed = [a for a in actions if not a.get("skipped")]
    ok = all(bool(a.get("ok")) for a in executed) if executed else True
    return {"udid": udid, "platform": "android", "ok": ok, "actions": actions}


def _clean_ios_device(udid: str) -> dict[str, Any]:
    return {
        "udid": udid,
        "platform": "ios",
        "ok": True,
        "actions": [
            {
                "action": "ios_home_noop",
                "ok": True,
                "detail": "best-effort no-op",
            }
        ],
    }


def run_post_job_cleanroom(
    platform: str,
    udids: list[str],
    *,
    package_name: str = "",
    log_fn: Callable[[str], Any] | None = None,
) -> dict[str, Any]:
    """任务结束后对目标设备执行洁净室复位（受环境变量控制，永不抛异常）。"""
    plat = (platform or "").strip().lower()
    if not _env_bool("MC_RUNNER_DEVICE_CLEANROOM", default=False):
        return {
            "enabled": False,
            "platform": plat,
            "devices": [],
            "skipped_reason": "disabled",
            "ok": True,
        }

    clear_data = _env_bool("MC_RUNNER_CLEANROOM_CLEAR_DATA", default=True)
    uninstall_app = _env_bool("MC_RUNNER_CLEANROOM_UNINSTALL_APP", default=False)
    timeout_s = _env_timeout_s("MC_RUNNER_CLEANROOM_TIMEOUT_S", default=15.0)

    clean_udids = [str(u).strip() for u in (udids or []) if str(u).strip()]
    if not clean_udids:
        return {
            "enabled": True,
            "platform": plat,
            "timeout_s": timeout_s,
            "clear_data": clear_data,
            "uninstall_app": uninstall_app,
            "devices": [],
            "skipped_reason": "no_devices",
            "ok": True,
        }

    if plat not in ("android", "ios"):
        return {
            "enabled": True,
            "platform": plat,
            "timeout_s": timeout_s,
            "clear_data": clear_data,
            "uninstall_app": uninstall_app,
            "devices": [],
            "skipped_reason": "unsupported_platform",
            "ok": True,
        }

    device_reports: list[dict[str, Any]] = []
    for udid in clean_udids:
        if not is_valid_udid(udid):
            _emit_log(log_fn, f"[runner] WARN cleanroom skip invalid udid={udid!r}")
            device_reports.append({
                "udid": udid,
                "platform": plat,
                "ok": False,
                "skipped": True,
                "reason": "invalid_udid",
                "actions": [],
            })
            continue
        if plat == "android":
            report = _clean_android_device(
                udid,
                package_name=package_name,
                clear_data=clear_data,
                uninstall_app=uninstall_app,
                timeout_s=timeout_s,
                log_fn=log_fn,
            )
        else:
            report = _clean_ios_device(udid)
        device_reports.append(report)

    overall_ok = all(bool(d.get("ok")) for d in device_reports)
    _emit_log(
        log_fn,
        f"[runner] cleanroom done platform={plat} devices={len(device_reports)} ok={overall_ok}",
    )
    return {
        "enabled": True,
        "platform": plat,
        "timeout_s": timeout_s,
        "clear_data": clear_data,
        "uninstall_app": uninstall_app,
        "devices": device_reports,
        "ok": overall_ok,
    }
