"""iOS 远控「控制」页：系统弹窗 / 键入 / 截图 / 双指缩放 / 息屏省电 / 唤醒解锁。"""

from __future__ import annotations

import base64
from typing import Any

from autopilot_platform.ap.keywords.registry import KeywordError
from ..shared.coords import map_display_to_device
from .input_dispatch import _wda_pinch_fallback, press_wda_button

_KEYS = {
    "backspace": "\b",
    "delete": "\b",
    "enter": "\n",
    "return": "\n",
    "tab": "\t",
    "space": " ",
}


def _resolve_alert_target(wda: Any, fallback_wda: Any = None) -> Any:
    if getattr(wda, "backend_name", "") == "coredevice" and fallback_wda is not None:
        return fallback_wda
    return wda


def get_alert(wda: Any, *, fallback_wda: Any = None) -> dict[str, Any]:
    target = _resolve_alert_target(wda, fallback_wda)
    if getattr(target, "backend_name", "") == "coredevice":
        return {
            "present": False,
            "text": "",
            "buttons": [],
            "backend": "coredevice",
            "supported": False,
        }
    try:
        text = str(target.alert_text() or "")
    except KeywordError:
        text = ""
    present = bool(text.strip())
    buttons: list[str] = []
    if present:
        try:
            buttons = [str(item) for item in (target.alert_buttons() or [])]
        except KeywordError:
            buttons = []
    return {
        "present": present,
        "text": text,
        "buttons": buttons,
        "backend": getattr(target, "backend_name", "wda"),
        "supported": True,
    }


def alert_action(wda: Any, action: str, *, fallback_wda: Any = None) -> dict[str, Any]:
    target = _resolve_alert_target(wda, fallback_wda)
    verb = (action or "").strip().lower()
    if verb == "accept":
        target.alert_accept()
    elif verb == "dismiss":
        target.alert_dismiss()
    else:
        raise ValueError(f"未知弹窗动作 '{action}'（accept/dismiss）")
    return {"action": verb, "ok": True}


def input_text(wda: Any, text: str) -> dict[str, Any]:
    payload = str(text or "")
    if not payload:
        raise ValueError("输入文本为空")
    wda.send_keys(payload)
    return {"ok": True, "length": len(payload)}


def input_key(wda: Any, name: str) -> dict[str, Any]:
    key = (name or "").strip().lower()
    char = _KEYS.get(key)
    if char is None:
        raise ValueError(f"未知按键 '{name}'（backspace/enter/tab/space）")
    wda.send_keys(char)
    return {"ok": True, "key": key}


def screenshot(wda: Any) -> dict[str, Any]:
    png = wda.screenshot_png()
    if not png:
        raise RuntimeError("iOS 截图为空")
    b64 = base64.b64encode(png).decode("ascii")
    return {"image": f"data:image/png;base64,{b64}", "mime": "image/png"}


def pinch(
    wda: Any,
    *,
    x: float | None = None,
    y: float | None = None,
    scale: float = 1.5,
    duration: float = 0.35,
    display_w: float = 0.0,
    display_h: float = 0.0,
) -> dict[str, Any]:
    size = wda.window_size() if hasattr(wda, "window_size") else {}
    dev_w = float((size or {}).get("width") or 0) or 390.0
    dev_h = float((size or {}).get("height") or 0) or 844.0
    box_w = float(display_w) if display_w > 0 else dev_w
    box_h = float(display_h) if display_h > 0 else dev_h
    cx_raw = box_w / 2.0 if x is None else float(x)
    cy_raw = box_h / 2.0 if y is None else float(y)
    sx, sy = map_display_to_device(
        cx_raw,
        cy_raw,
        display_w=box_w,
        display_h=box_h,
        device_w=dev_w,
        device_h=dev_h,
    )
    sc = max(0.2, min(4.0, float(scale or 1.5)))
    dur_raw = float(duration or 0.35)
    dur_sec = dur_raw / 1000.0 if dur_raw > 10.0 else dur_raw
    if hasattr(wda, "pinch"):
        wda.pinch(sx, sy, scale=sc, duration=dur_sec)
    else:
        _wda_pinch_fallback(
            wda,
            sx,
            sy,
            scale=sc,
            duration_ms=int(dur_sec * 1000),
            device_w=dev_w,
            device_h=dev_h,
        )
    return {"ok": True, "scale": sc}


def stealth_dim(wda: Any, enable: Any = None) -> dict[str, Any]:
    if not hasattr(wda, "stealth_dim"):
        raise PermissionError("当前控制后端不支持物理背光省电调暗（需要 iOS 27+ CoreDevice HID）")
    target = None if enable is None else bool(enable)
    dimmed = bool(wda.stealth_dim(target))
    return {"ok": True, "dimmed": dimmed}


def wake_unlock(wda: Any, passcode: str = "") -> dict[str, Any]:
    clean_code = str(passcode or "")
    if hasattr(wda, "wake_unlock"):
        unlocked = bool(wda.wake_unlock(clean_code))
        return {"ok": unlocked, "unlocked": unlocked, "rate_limited": not unlocked}
    press_wda_button(wda, "unlock")
    return {"ok": True, "unlocked": True, "rate_limited": False}
