"""浏览器 input JSON → iOS 27+ CoreDevice 原生 HID 实时触控 或 WDA 兜底触控。"""

from __future__ import annotations

import json
import logging
import threading
from typing import Any, Callable

from ..shared.coords import map_display_to_device

_log = logging.getLogger(__name__)


def _home_indicator_swipe(wda: Any) -> None:
    """Face ID 机型上 WDA pressButton(home) 偶发空操作时，补一次从底边上滑回桌面。"""
    size = wda.window_size() if hasattr(wda, "window_size") else {}
    try:
        width = int((size or {}).get("width") or 0)
        height = int((size or {}).get("height") or 0)
    except (TypeError, ValueError, AttributeError):
        width, height = 0, 0
    if width <= 0 or height <= 0:
        width, height = 390, 844
    start_x = max(1, width // 2)
    start_y = max(8, height - 4)
    end_y = max(1, int(height * 0.55))
    if hasattr(wda, "drag_from_to_for_duration"):
        wda.drag_from_to_for_duration(start_x, start_y, start_x, end_y, 0.12)
        return
    if hasattr(wda, "swipe"):
        wda.swipe(start_x, start_y, start_x, end_y, duration_ms=180)


def _wda_pinch_fallback(
    wda: Any,
    cx: float,
    cy: float,
    *,
    scale: float,
    duration_ms: int,
    device_w: float,
    device_h: float,
) -> None:
    """WDA 兜底模式下的 W3C 双指缩放手势。"""
    if not hasattr(wda, "actions"):
        return
    w = max(100.0, float(device_w or 390.0))
    h = max(100.0, float(device_h or 844.0))
    span = min(w, h) * 0.12
    sc = max(0.25, min(3.5, float(scale or 1.5)))
    if sc >= 1.0:
        r0 = span * 0.5
        r1 = min(min(w, h) * 0.4, r0 * sc)
    else:
        r0 = min(min(w, h) * 0.35, span / sc)
        r1 = span * 0.35
    dur = max(100, min(2000, int(duration_ms)))

    def _clamp_pt(px: float, py: float) -> tuple[int, int]:
        return (
            int(max(2, min(w - 2, round(px)))),
            int(max(2, min(h - 2, round(py)))),
        )

    f1_start = _clamp_pt(cx - r0, cy - r0 * 0.4)
    f1_end = _clamp_pt(cx - r1, cy - r1 * 0.4)
    f2_start = _clamp_pt(cx + r0, cy + r0 * 0.4)
    f2_end = _clamp_pt(cx + r1, cy + r1 * 0.4)
    wda.actions(
        [
            {
                "type": "pointer",
                "id": "finger1",
                "parameters": {"pointerType": "touch"},
                "actions": [
                    {"type": "pointerMove", "duration": 0, "x": f1_start[0], "y": f1_start[1]},
                    {"type": "pointerDown", "button": 0},
                    {"type": "pause", "duration": 30},
                    {"type": "pointerMove", "duration": dur, "x": f1_end[0], "y": f1_end[1]},
                    {"type": "pointerUp", "button": 0},
                ],
            },
            {
                "type": "pointer",
                "id": "finger2",
                "parameters": {"pointerType": "touch"},
                "actions": [
                    {"type": "pointerMove", "duration": 0, "x": f2_start[0], "y": f2_start[1]},
                    {"type": "pointerDown", "button": 0},
                    {"type": "pause", "duration": 30},
                    {"type": "pointerMove", "duration": dur, "x": f2_end[0], "y": f2_end[1]},
                    {"type": "pointerUp", "button": 0},
                ],
            },
        ]
    )


# 对齐 WebAppFlaskauto-iOS ios_control_service.button：
# CoreDevice 模式下走 IndigoHID Consumer Page；WDA 模式下 home → pressButton("home")，
# lock/unlock → 顶层 /wda/lock|/wda/unlock。
_WDA_PRESS_NAMES = {
    "home": "home",
    "volumeup": "volumeUp",
    "volumedown": "volumeDown",
    "volume_up": "volumeUp",
    "volume_down": "volumeDown",
    "brightnessup": "brightnessup",
    "brightnessdown": "brightnessdown",
    "eject": "eject",
    "snapshot": "snapshot",
}
_INPUT_TYPES = frozenset(
    {
        "touch",
        "double_tap",
        "pinch",
        "text",
        "home",
        "lock",
        "unlock",
        "press_button",
        "clipboard.get",
        "clipboard.set",
        "swipe",
        "scroll",
        "stealth_dim",
        "wake_unlock",
    }
)


def _is_coredevice_controller(ctrl: Any) -> bool:
    return getattr(ctrl, "backend_name", "") == "coredevice"


def _can_stream_coredevice_touch(ctrl: Any) -> bool:
    if not _is_coredevice_controller(ctrl):
        return False
    checker = getattr(ctrl, "can_stream_touch", None)
    if callable(checker):
        return bool(checker())
    return hasattr(ctrl, "touch_event")


def _unwrap_input(evt: dict[str, Any]) -> dict[str, Any]:
    nested = evt.get("payload")
    if evt.get("t") or not isinstance(nested, dict):
        return evt
    if nested.get("t"):
        return dict(nested)
    return evt


def _event_display_size(
    evt: dict[str, Any], display_w: float, display_h: float
) -> tuple[float, float]:
    dw = evt.get("display_w")
    if dw is None:
        dw = evt.get("display_width")
    dh = evt.get("display_h")
    if dh is None:
        dh = evt.get("display_height")
    try:
        box_w = float(dw) if dw is not None else float(display_w)
        box_h = float(dh) if dh is not None else float(display_h)
    except (TypeError, ValueError):
        return float(display_w), float(display_h)
    if box_w <= 0 or box_h <= 0:
        return float(display_w), float(display_h)
    return box_w, box_h


def coerce_input_event(msg: dict[str, Any]) -> dict[str, Any] | None:
    """兼容 WS 信封 type=event/name=input、以及拆开后顶层 {t: home}。"""
    candidates: list[dict[str, Any]] = [msg]
    nested = msg.get("payload")
    if isinstance(nested, dict):
        candidates.append(nested)
        inner = nested.get("payload")
        if isinstance(inner, dict):
            candidates.append(inner)
    for item in candidates:
        if str(item.get("t") or "") in _INPUT_TYPES:
            return item
    kind = str(msg.get("type") or msg.get("name") or "")
    if kind == "input" and isinstance(nested, dict):
        return nested
    return None


def press_wda_button(wda: Any, name: str) -> None:
    key = (name or "").strip()
    low = key.lower()
    mapped = _WDA_PRESS_NAMES.get(low, key)
    is_cd = _is_coredevice_controller(wda)

    def _run(*, swallow: bool) -> None:
        try:
            if low == "lock" and hasattr(wda, "lock"):
                wda.lock()
                return
            if low == "unlock" and hasattr(wda, "unlock"):
                wda.unlock()
                return
            if mapped == "home":
                try:
                    if hasattr(wda, "press_button"):
                        wda.press_button("home")
                        return
                    if hasattr(wda, "home"):
                        wda.home()
                        return
                except Exception as home_exc:  # noqa: BLE001
                    _log.warning("ios button home press failed: %s", home_exc)
                    if is_cd:
                        raise
                    print(
                        f"[runner] remote ios button home press failed, swipe: {home_exc}",
                        flush=True,
                    )
                _home_indicator_swipe(wda)
                return
            if mapped and hasattr(wda, "press_button"):
                wda.press_button(mapped)
        except Exception as exc:  # noqa: BLE001
            _log.warning("ios button %s: %s", key or mapped, exc)
            print(
                f"[runner] remote ios button {key or mapped}: {exc}",
                flush=True,
            )
            if not swallow:
                raise

    # WDA HTTP 的 /wda/lock|/wda/unlock 在锁屏动画期可能阻塞 15s，因此异步派生；
    # CoreDevice IndigoHID 锁屏瞬时返回，但 unlock 含滑动+输密码仍走后台避免阻塞触控。
    if low == "unlock" or (low == "lock" and not is_cd):
        threading.Thread(
            target=lambda: _run(swallow=True),
            name=f"ios-btn-{low}",
            daemon=True,
        ).start()
        return
    _run(swallow=False)


def _press_wda_button(wda: Any, name: str) -> None:
    press_wda_button(wda, name)


class TouchState:
    """WDA 模式下将 action 0/1/2 序列收敛为 tap / swipe / long_press；
    CoreDevice HID 模式下跟踪实时连续触控流（down / move / up）状态。
    """

    def __init__(self) -> None:
        self._down: tuple[float, float] | None = None
        self._last: tuple[float, float] | None = None
        self._moved = False
        self._t0 = 0.0
        self.streaming_active = False
        self.last_stream_pt: tuple[float, float] | None = None

    def reset(self) -> None:
        self._down = None
        self._last = None
        self._moved = False
        self._t0 = 0.0
        self.streaming_active = False
        self.last_stream_pt = None

    def feed(
        self, action: int, x: float, y: float
    ) -> tuple[str, float, float, float, float] | None:
        """返回 (kind, x0, y0, x1, y1)；kind 为 tap|swipe|long_press。"""
        import time

        if action == 3:
            self.reset()
            return None
        if action == 0:
            self._down = (x, y)
            self._last = (x, y)
            self._moved = False
            self._t0 = time.monotonic()
            return None
        if action == 2:
            if self._down is None:
                self._down = (x, y)
                self._t0 = time.monotonic()
            self._last = (x, y)
            if self._down is not None:
                dx = abs(x - self._down[0])
                dy = abs(y - self._down[1])
                if dx > 8 or dy > 8:
                    self._moved = True
            return None
        if action == 1:
            start = self._down or self._last or (x, y)
            end = (x, y)
            moved = self._moved
            held = (time.monotonic() - self._t0) if self._t0 else 0.0
            self.reset()
            if moved:
                return "swipe", start[0], start[1], end[0], end[1]
            if held >= 0.55:
                return "long_press", start[0], start[1], end[0], end[1]
            return "tap", start[0], start[1], end[0], end[1]
        return None


def dispatch_input(
    wda: Any,
    raw: dict[str, Any] | str,
    *,
    touch_state: TouchState,
    display_w: float,
    display_h: float,
    device_w: float,
    device_h: float,
    reply: Callable[[dict[str, Any]], None] | None = None,
) -> None:
    if wda is None:
        return
    try:
        evt = json.loads(raw) if isinstance(raw, str) else dict(raw)
    except (TypeError, ValueError):
        return
    evt = _unwrap_input(evt)
    t = evt.get("t")
    if (
        display_w > 0
        and display_h > 0
        and device_w > 0
        and device_h > 0
        and (display_w > display_h) != (device_w > device_h)
    ):
        device_w, device_h = device_h, device_w
    try:
        if t == "touch":
            box_w, box_h = _event_display_size(evt, display_w, display_h)
            x = float(evt["x"])
            y = float(evt["y"])
            action = int(evt.get("action", 0))

            # iOS 27+ CoreDevice 原生 HID 实时连续触控链路（down / move / up 零延迟跟手）
            if _can_stream_coredevice_touch(wda):
                sx, sy = map_display_to_device(
                    x,
                    y,
                    display_w=box_w,
                    display_h=box_h,
                    device_w=device_w,
                    device_h=device_h,
                )
                if action == 0:
                    touch_state.reset()
                    touch_state.streaming_active = True
                    touch_state.last_stream_pt = (float(sx), float(sy))
                    wda.touch_event("down", sx, sy)
                elif action == 2:
                    if not touch_state.streaming_active:
                        touch_state.streaming_active = True
                        touch_state.last_stream_pt = (float(sx), float(sy))
                        wda.touch_event("down", sx, sy)
                        return
                    prev = touch_state.last_stream_pt
                    if (
                        prev is not None
                        and abs(float(sx) - prev[0]) < 1.0
                        and abs(float(sy) - prev[1]) < 1.0
                    ):
                        return
                    touch_state.last_stream_pt = (float(sx), float(sy))
                    wda.touch_event("move", sx, sy)
                elif action in (1, 3):
                    was_active = touch_state.streaming_active
                    last_pt = touch_state.last_stream_pt
                    touch_state.reset()
                    if was_active:
                        ux = sx if action == 1 or last_pt is None else last_pt[0]
                        uy = sy if action == 1 or last_pt is None else last_pt[1]
                        wda.touch_event("up", ux, uy)
                return
            if touch_state.streaming_active:
                touch_state.streaming_active = False
                touch_state.last_stream_pt = None

            # 原有 WDA 兜底链路：收敛 action 0/2/1 为 tap / long_press / swipe
            result = touch_state.feed(action, x, y)
            if result is None:
                return
            kind, x0, y0, x1, y1 = result
            sx, sy = map_display_to_device(
                x0,
                y0,
                display_w=box_w,
                display_h=box_h,
                device_w=device_w,
                device_h=device_h,
            )
            ex, ey = map_display_to_device(
                x1,
                y1,
                display_w=box_w,
                display_h=box_h,
                device_w=device_w,
                device_h=device_h,
            )
            if kind == "tap":
                wda.tap(sx, sy)
            elif kind == "long_press":
                if hasattr(wda, "long_press"):
                    wda.long_press(sx, sy, duration_ms=800)
                else:
                    wda.tap(sx, sy)
            else:
                dur = int(evt.get("duration", 300))

                def _swipe() -> None:
                    try:
                        wda.swipe(sx, sy, ex, ey, duration_ms=dur)
                    except Exception as swipe_err:  # noqa: BLE001
                        _log.warning("wda swipe: %s", swipe_err)

                threading.Thread(target=_swipe, name="ios-swipe", daemon=True).start()
        elif t == "double_tap":
            box_w, box_h = _event_display_size(evt, display_w, display_h)
            x = float(evt["x"])
            y = float(evt["y"])
            sx, sy = map_display_to_device(
                x,
                y,
                display_w=box_w,
                display_h=box_h,
                device_w=device_w,
                device_h=device_h,
            )
            if hasattr(wda, "double_tap"):
                wda.double_tap(sx, sy)
            else:
                wda.tap(sx, sy)
        elif t == "pinch":
            box_w, box_h = _event_display_size(evt, display_w, display_h)
            cx_raw = float(evt.get("x", box_w / 2.0))
            cy_raw = float(evt.get("y", box_h / 2.0))
            sx, sy = map_display_to_device(
                cx_raw,
                cy_raw,
                display_w=box_w,
                display_h=box_h,
                device_w=device_w,
                device_h=device_h,
            )
            scale = float(evt.get("scale", 1.5))
            dur_raw = float(evt.get("duration", 0.35))
            dur_sec = dur_raw / 1000.0 if dur_raw > 10.0 else dur_raw
            if hasattr(wda, "pinch"):
                wda.pinch(sx, sy, scale=scale, duration=dur_sec)
            else:
                _wda_pinch_fallback(
                    wda,
                    sx,
                    sy,
                    scale=scale,
                    duration_ms=int(dur_sec * 1000),
                    device_w=device_w,
                    device_h=device_h,
                )
        elif t == "text":
            text = str(evt.get("text") or "")
            if text and hasattr(wda, "send_keys"):
                wda.send_keys(text)
        elif t == "home":
            _press_wda_button(wda, "home")
        elif t in ("lock", "unlock"):
            _press_wda_button(wda, str(t))
        elif t == "press_button":
            _press_wda_button(wda, str(evt.get("name") or ""))
        elif t == "stealth_dim":
            if hasattr(wda, "stealth_dim"):
                raw_enable = evt.get("enable")
                dimmed = wda.stealth_dim(
                    None if raw_enable is None else bool(raw_enable)
                )
                if reply is not None:
                    reply(
                        {
                            "t": "device.stealth_dim.result",
                            "ok": True,
                            "dimmed": dimmed,
                            "request_id": str(evt.get("request_id") or ""),
                        }
                    )
        elif t == "wake_unlock":
            code = str(evt.get("passcode") or "")
            if hasattr(wda, "wake_unlock"):
                unlocked = bool(wda.wake_unlock(code))
            else:
                _press_wda_button(wda, "unlock")
                unlocked = True
            if reply is not None:
                reply(
                    {
                        "t": "device.wake_unlock.result",
                        "ok": unlocked,
                        "unlocked": unlocked,
                        "request_id": str(evt.get("request_id") or ""),
                    }
                )
        elif t == "clipboard.get":
            text = wda.get_pasteboard()
            if reply is not None:
                reply(
                    {
                        "t": "clipboard.value",
                        "text": text,
                        "request_id": str(evt.get("request_id") or ""),
                    }
                )
        elif t == "clipboard.set":
            wda.set_pasteboard(str(evt.get("text") or ""))
            if reply is not None:
                reply(
                    {
                        "t": "clipboard.ack",
                        "ok": True,
                        "request_id": str(evt.get("request_id") or ""),
                    }
                )
        elif t == "swipe":
            box_w, box_h = _event_display_size(evt, display_w, display_h)
            sx, sy = map_display_to_device(
                float(evt["startX"]),
                float(evt["startY"]),
                display_w=box_w,
                display_h=box_h,
                device_w=device_w,
                device_h=device_h,
            )
            ex, ey = map_display_to_device(
                float(evt["endX"]),
                float(evt["endY"]),
                display_w=box_w,
                display_h=box_h,
                device_w=device_w,
                device_h=device_h,
            )
            dur = int(evt.get("duration", 300))
            if _is_coredevice_controller(wda):
                wda.swipe(sx, sy, ex, ey, duration_ms=dur)
            else:
                wda.swipe(sx, sy, ex, ey, duration_ms=dur)
        elif t == "scroll":
            box_w, box_h = _event_display_size(evt, display_w, display_h)
            x = float(evt["x"])
            y = float(evt["y"])
            h = int(evt.get("h", 0))
            v = int(evt.get("v", 0))
            sx, sy = map_display_to_device(
                x,
                y,
                display_w=box_w,
                display_h=box_h,
                device_w=device_w,
                device_h=device_h,
            )
            ex = sx + h
            ey = sy + v
            dur = int(evt.get("duration", 120))
            if _is_coredevice_controller(wda):
                wda.swipe(int(sx), int(sy), int(ex), int(ey), duration_ms=dur)
            else:
                def _scroll_swipe() -> None:
                    try:
                        wda.swipe(int(sx), int(sy), int(ex), int(ey), duration_ms=dur)
                    except Exception as scroll_err:  # noqa: BLE001
                        _log.warning("ios scroll swipe: %s", scroll_err)

                threading.Thread(
                    target=_scroll_swipe, name="ios-scroll", daemon=True
                ).start()
    except Exception as exc:  # noqa: BLE001
        _log.warning("ios input dispatch (%s): %s", t, exc)
