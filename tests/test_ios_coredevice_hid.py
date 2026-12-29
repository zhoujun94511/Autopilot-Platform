"""iOS 27+ CoreDevice HID 远控主链路与 WDA/MJPEG 全链路兜底回归单测。"""

from __future__ import annotations

import asyncio
import struct
import sys
import threading
import time
import types
from typing import Any

import pytest

from autopilot_platform.runner.remote.ios import command_dispatch, device_info
from autopilot_platform.runner.remote.ios.core_device_controller import (
    CoreDeviceController,
    build_two_finger_report,
    char_to_hid_usages,
    match_process_pids,
    passcode_key_reports,
    relock_allowed,
    to_hid_point,
)
from autopilot_platform.runner.remote.ios.core_device_session import (
    CoreDeviceError,
    CoreDeviceErrorCode,
    classify_ios_error,
    normalize_orientation,
    resolve_ios_control_mode,
)
from autopilot_platform.runner.remote.ios.hevc_stream import SsrcPicker, extend_seq
from autopilot_platform.runner.remote.ios.input_dispatch import TouchState, dispatch_input
from autopilot_platform.runner.remote.ios.session import IosRemoteSession


def test_to_hid_point_all_orientations() -> None:
    assert normalize_orientation("PORTRAIT") == "PORTRAIT"
    assert normalize_orientation("UIInterfaceOrientationLandscapeLeft") == "LANDSCAPE_LEFT"
    assert normalize_orientation("LANDSCAPE_RIGHT") == "LANDSCAPE_RIGHT"
    assert normalize_orientation("PORTRAIT_UPSIDEDOWN") == "PORTRAIT_UPSIDEDOWN"

    # Portrait center -> (32768, 32768)
    hx, hy = to_hid_point(500, 1000, 1000, 2000, "PORTRAIT")
    assert (hx, hy) == (32768, 32768)

    # Upside down top-left -> bottom-right in portrait HID space
    assert to_hid_point(0, 0, 1000, 2000, "PORTRAIT_UPSIDEDOWN") == (65535, 65535)

    # Landscape left & right map landscape (2000 x 1000) into portrait u16
    assert to_hid_point(2000, 0, 1000, 2000, "LANDSCAPE_LEFT") == (0, 0)
    assert to_hid_point(0, 1000, 1000, 2000, "LANDSCAPE_RIGHT") == (0, 0)


def test_two_finger_report_and_keyboard_helpers() -> None:
    rep_down = build_two_finger_report(True, (1000, 2000), (3000, 4000), timestamp=123456)
    rep_up = build_two_finger_report(False, (1000, 2000), (3000, 4000), timestamp=123456)
    assert len(rep_down) == 58
    assert len(rep_up) == 58
    assert rep_down[0] == 0x09 and rep_down[1] == 0x02
    assert rep_down[3] == 0xC2 and rep_up[3] == 0x02
    assert struct.unpack("<HH", rep_down[4:8]) == (1000, 2000)
    assert rep_down[8] == 0x06 and rep_down[9] == 0xC2
    assert struct.unpack("<HH", rep_down[10:14]) == (3000, 4000)

    assert char_to_hid_usages("a") == [0x04]
    assert char_to_hid_usages("A") == [0xE1, 0x04]
    assert len(passcode_key_reports("123456")) == 6
    alnum = passcode_key_reports("Ab12!")
    assert alnum[-1] == [0x28]  # non-4/6-digit appends Return

    attempts: list[float] = []
    assert relock_allowed(100.0, None, attempts) is True
    assert relock_allowed(100.5, 100.0, attempts) is False  # < 1.0s cooldown
    assert relock_allowed(102.0, 100.0, attempts) is True
    assert relock_allowed(104.0, 102.0, attempts) is True
    assert relock_allowed(106.0, 104.0, attempts) is False  # max 3 in 30s


def test_match_process_pids_private_var_normalization() -> None:
    procs = [
        {
            "processIdentifier": 412,
            "executableURL": {
                "relative": "file:///private/var/containers/Bundle/Application/UUID-1/Demo.app/Demo"
            },
        },
        {"pid": 999, "executableURL": "file:///Applications/MobileSafari.app/MobileSafari"},
    ]
    matched = match_process_pids(
        procs,
        "com.example.demo",
        "/var/containers/Bundle/Application/UUID-1/Demo.app",
    )
    assert matched == [412]


def test_ssrc_picker_and_extend_seq() -> None:
    assert extend_seq(0, 65534) == 65534
    assert extend_seq(65534, 65535) == 65535
    assert extend_seq(65535, 0) == 65536
    assert extend_seq(65536, 65530) == 65536  # out-of-order older packet does not regress

    picker = SsrcPicker(initial_need=2, switch_after=4)
    assert picker.push(0x1111, (1, b"a", False)) is None
    locked = picker.push(0x1111, (2, b"b", True))
    assert locked == (True, [(1, b"a", False), (2, b"b", True)])
    # Stray lone iOS 27 packet from random SSRC is ignored!
    assert picker.push(0x9999, (12, b"stray", True)) is None
    assert picker.push(0x1111, (3, b"c", True)) == (False, [(3, b"c", True)])


def test_classify_ios_error_and_control_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    e9022 = classify_ios_error(RuntimeError("CoreDevice error 9022: call is currently in progress"))
    assert e9022.code == CoreDeviceErrorCode.DEVICE_IN_CALL
    e9021 = classify_ios_error(RuntimeError("code 9021 requires iOS 27"))
    assert e9021.code == CoreDeviceErrorCode.IOS_VERSION_UNSUPPORTED

    monkeypatch.setenv("IOS_CONTROL_MODE", "auto")
    assert resolve_ios_control_mode("27.0", hevc_wanted=True, hid_available=True) == "coredevice"
    assert resolve_ios_control_mode("18.4", hevc_wanted=True, hid_available=True) == "wda"
    assert resolve_ios_control_mode("27.1", hevc_wanted=False, hid_available=True) == "wda"
    monkeypatch.setenv("IOS_CONTROL_MODE", "wda")
    assert resolve_ios_control_mode("27.1", hevc_wanted=True, hid_available=True) == "wda"


class _FakeSharedSession:
    def __init__(self, udid: str = "00008130-TESTUDID") -> None:
        self.udid = udid
        self.alive = True
        self.rsd = object()
        self.media_stream_active = True
        self.hid_lock = asyncio.Lock()
        self.touch_events: list[tuple[int, int, int]] = []
        self.reports: list[tuple[int, bytes]] = []
        self.keyboard_events: list[tuple[int, list[int]]] = []
        self.button_events: list[tuple[int, int, int]] = []
        self.reset_count = 0
        self.fail_next_touch = False

    def set_media_stream_active(self, active: bool) -> None:
        self.media_stream_active = bool(active)

    def run(self, coro: Any, timeout: float = 15.0) -> Any:
        _ = timeout
        return asyncio.run(coro)

    async def get_universal_hid(self) -> Any:
        parent = self

        class _Uni:
            @staticmethod
            async def send_touchscreen(state: int, hx: int, hy: int) -> None:
                if parent.fail_next_touch:
                    parent.fail_next_touch = False
                    raise RuntimeError("broken hid pipe")
                parent.touch_events.append((state, hx, hy))

            @staticmethod
            async def send_report(surface: int, report: bytes) -> None:
                parent.reports.append((surface, report))

            @staticmethod
            async def send_keyboard(kb_id: int, usages: list[int]) -> None:
                parent.keyboard_events.append((kb_id, list(usages)))

        return _Uni()

    @staticmethod
    async def get_keyboard_service_id() -> int:
        return 7

    async def get_indigo_hid(self) -> Any:
        parent = self

        class _Indigo:
            @staticmethod
            async def send_button(page: int, usage: int, state: int) -> None:
                parent.button_events.append((page, usage, state))

        return _Indigo()

    async def reset_hid(self) -> None:
        self.reset_count += 1


def _install_fake_coredevice_modules(monkeypatch: pytest.MonkeyPatch, pasteboard_store: dict[str, str]) -> None:
    hid_mod = types.ModuleType("pymobiledevice3.remote.core_device.hid_service")
    hid_mod.TOUCHSCREEN_STATE_CONTACT = 1  # type: ignore[attr-defined]
    hid_mod.TOUCHSCREEN_STATE_RELEASE = 0  # type: ignore[attr-defined]
    hid_mod.DIGITIZER_SURFACE_MAIN_TOUCHSCREEN = 9  # type: ignore[attr-defined]
    hid_mod.HID_BUTTON_STATE_DOWN = 1  # type: ignore[attr-defined]
    hid_mod.HID_BUTTON_STATE_UP = 0  # type: ignore[attr-defined]

    class _FakePasteboardService:
        def __init__(self, _rsd: Any) -> None:
            pass

        async def __aenter__(self) -> "_FakePasteboardService":
            return self

        async def __aexit__(self, *_args: Any) -> None:
            return None

        @staticmethod
        async def set_text(text: str) -> None:
            pasteboard_store["text"] = text

        @staticmethod
        async def get_text() -> str:
            return pasteboard_store.get("text", "")

    pb_mod = types.ModuleType("pymobiledevice3.remote.core_device.pasteboard_service")
    pb_mod.PasteboardService = _FakePasteboardService  # type: ignore[attr-defined]

    class _FakeScreenCaptureService:
        def __init__(self, _rsd: Any) -> None:
            pass

        async def __aenter__(self) -> "_FakeScreenCaptureService":
            return self

        async def __aexit__(self, *_args: Any) -> None:
            return None

        @staticmethod
        async def capture_screenshot() -> dict[str, bytes]:
            return {"image": b"\x89PNG\r\n\x1a\nfake-png"}

    cap_mod = types.ModuleType("pymobiledevice3.remote.core_device.screen_capture_service")
    cap_mod.ScreenCaptureService = _FakeScreenCaptureService  # type: ignore[attr-defined]

    monkeypatch.setitem(sys.modules, "pymobiledevice3.remote.core_device.hid_service", hid_mod)
    monkeypatch.setitem(sys.modules, "pymobiledevice3.remote.core_device.pasteboard_service", pb_mod)
    monkeypatch.setitem(
        sys.modules, "pymobiledevice3.remote.core_device.screen_capture_service", cap_mod
    )


def test_coredevice_controller_hid_actions_and_dispatch(monkeypatch: pytest.MonkeyPatch) -> None:
    pb_store: dict[str, str] = {}
    _install_fake_coredevice_modules(monkeypatch, pb_store)
    sess = _FakeSharedSession()
    ctrl = CoreDeviceController(sess)  # type: ignore[arg-type]
    ctrl.set_portrait_size(1000, 2000)

    # Media stream guard
    sess.set_media_stream_active(False)
    with pytest.raises(CoreDeviceError) as exc_info:
        ctrl.tap(500, 1000)
    assert exc_info.value.code == CoreDeviceErrorCode.SCREEN_PROVIDER_FAILED

    # Transport error resets HID cache
    sess.set_media_stream_active(True)
    sess.fail_next_touch = True
    with pytest.raises(RuntimeError):
        ctrl.tap(500, 1000)
    assert sess.reset_count == 1

    # Continuous real-time touch via dispatch_input (down -> jitter skipped -> move -> up)
    touch_state = TouchState()
    dispatch_input(
        ctrl,
        {"t": "touch", "x": 100, "y": 200, "action": 0},
        touch_state=touch_state,
        display_w=1000,
        display_h=2000,
        device_w=1000,
        device_h=2000,
    )
    dispatch_input(
        ctrl,
        {"t": "touch", "x": 100.3, "y": 200.2, "action": 2},
        touch_state=touch_state,
        display_w=1000,
        display_h=2000,
        device_w=1000,
        device_h=2000,
    )
    dispatch_input(
        ctrl,
        {"t": "touch", "x": 300, "y": 600, "action": 2},
        touch_state=touch_state,
        display_w=1000,
        display_h=2000,
        device_w=1000,
        device_h=2000,
    )
    dispatch_input(
        ctrl,
        {"t": "touch", "x": 300, "y": 600, "action": 1},
        touch_state=touch_state,
        display_w=1000,
        display_h=2000,
        device_w=1000,
        device_h=2000,
    )
    assert len(sess.touch_events) == 3  # down, 1 significant move, up
    assert sess.touch_events[0][0] == 1
    assert sess.touch_events[1][0] == 1
    assert sess.touch_events[2][0] == 0

    # Pinch, Unicode pasteboard text, stealth_dim, alert graceful response, screenshot
    replies: list[dict[str, Any]] = []
    command_dispatch.dispatch(
        ctrl,
        sess.udid,
        {"t": "device.pinch", "scale": 1.4, "duration": 0.12, "request_id": "r1"},
        replies.append,
    )
    assert replies[-1]["t"] == "device.pinch.result" and replies[-1]["ok"] is True
    assert sess.reports and len(sess.reports[0][1]) == 58

    command_dispatch.dispatch(
        ctrl,
        sess.udid,
        {"t": "input.text", "text": "你好iOS27", "request_id": "r2"},
        replies.append,
    )
    assert pb_store["text"] == "你好iOS27"
    assert any(usages == [0xE3, 0x19] for _, usages in sess.keyboard_events)

    command_dispatch.dispatch(
        ctrl,
        sess.udid,
        {"t": "device.stealth_dim", "enable": True, "request_id": "r3"},
        replies.append,
    )
    assert replies[-1]["dimmed"] is True and ctrl.dimmed is True

    command_dispatch.dispatch(
        ctrl,
        sess.udid,
        {"t": "alert.get", "request_id": "r4"},
        replies.append,
    )
    assert replies[-1]["supported"] is False and replies[-1]["backend"] == "coredevice"

    command_dispatch.dispatch(
        ctrl,
        sess.udid,
        {"t": "device.screenshot", "request_id": "r5"},
        replies.append,
    )
    assert str(replies[-1]["image"]).startswith("data:image/png;base64,")

    extras = device_info._wda_extras(ctrl)
    assert extras["control_backend"] == "coredevice"
    assert extras["stealth_dim_supported"] is True


def test_wda_fallback_touch_state_preserved() -> None:
    calls: list[tuple[str, Any]] = []

    class _FakeWda:
        @staticmethod
        def tap(x: float, y: float) -> None:
            calls.append(("tap", (round(x), round(y))))

        @staticmethod
        def swipe(x1: float, y1: float, x2: float, y2: float, duration_ms: int = 300) -> None:
            calls.append(("swipe", (round(x1), round(y1), round(x2), round(y2), duration_ms)))

    wda = _FakeWda()
    ts = TouchState()
    dispatch_input(
        wda,
        {"t": "touch", "x": 50, "y": 80, "action": 0},
        touch_state=ts,
        display_w=100,
        display_h=200,
        device_w=100,
        device_h=200,
    )
    assert calls == []
    dispatch_input(
        wda,
        {"t": "touch", "x": 52, "y": 81, "action": 1},
        touch_state=ts,
        display_w=100,
        display_h=200,
        device_w=100,
        device_h=200,
    )
    assert calls == [("tap", (50, 80))]


def test_session_startup_and_mid_session_fallback_to_wda(monkeypatch: pytest.MonkeyPatch) -> None:
    """验证：1) CoreDevice 启动异常自动回退原有 WDA+MJPEG；2) CoreDevice 运行中收到切换 MJPEG 时懒加载 WDA 接管控制与画面。"""
    statuses: list[tuple[str, str]] = []
    wda_boots: list[str] = []
    mjpeg_starts: list[str] = []

    class _FakePorts:
        tunnel_port = 28100
        wda_port = 18100
        mjpeg_port = 19100

    class _FakeRuntime:
        ports = _FakePorts()

    monkeypatch.setattr(
        "autopilot_platform.ap.runtime.device_runtime.acquire_device_runtime",
        lambda udid, plat: _FakeRuntime(),
    )
    monkeypatch.setattr(
        "autopilot_platform.ap.runtime.device_runtime.release_device_runtime",
        lambda udid: None,
    )

    # Case 1: CoreDevice prep fails -> seamlessly falls back to _prepare_wda_fallback
    s1 = IosRemoteSession(
        session_id="sess-fallback-1",
        udid="udid-ios27",
        post_media=lambda _b: True,  # type: ignore[return-value]
        poll_media=lambda: [],
        report_status=lambda st, msg: statuses.append((st, msg)),
    )
    s1._ios_version = "27.0"
    monkeypatch.setattr(s1, "_want_hevc", lambda: True)
    monkeypatch.setattr(
        "autopilot_platform.runner.remote.ios.session.resolve_ios_control_mode",
        lambda *_a, **_kw: "coredevice",
    )

    def _fail_cd(_log_fn: Any) -> None:
        raise CoreDeviceError(CoreDeviceErrorCode.DEVICE_IN_CALL, "9022 call in progress")

    class _StubWda:
        backend_name = "wda"

        @staticmethod
        def delete_session() -> None:
            return None

    def _fake_prepare_wda(self_obj: IosRemoteSession, _log_fn: Any) -> bool:
        wda_boots.append(self_obj.session_id)
        self_obj._wda_client = _StubWda()
        self_obj._wda = self_obj._wda_client
        self_obj._mjpeg_url = "http://127.0.0.1:19100"
        return True

    monkeypatch.setattr(s1, "_try_prepare_coredevice", _fail_cd)
    monkeypatch.setattr(IosRemoteSession, "_prepare_wda_fallback", _fake_prepare_wda)
    monkeypatch.setattr(s1, "_try_start_hevc", lambda _conn: False)
    monkeypatch.setattr(s1, "_start_mjpeg", lambda _conn: mjpeg_starts.append("s1"))

    def _stop_once_ready(st: str, msg: str) -> None:
        statuses.append((st, msg))

    s1._report = _stop_once_ready
    t1 = threading.Thread(target=s1._run)
    t1.start()
    deadline = time.monotonic() + 5.0
    while "s1" not in mjpeg_starts and time.monotonic() < deadline:
        time.sleep(0.05)
    s1.stop()
    t1.join(timeout=3.0)
    assert "sess-fallback-1" in wda_boots
    assert "s1" in mjpeg_starts
    assert any(st == "ready" for st, _ in statuses)

    # Case 2: Zero-WDA CoreDevice active -> browser configures provider="mjpeg" -> lazy WDA + MJPEG bring-up
    s2 = IosRemoteSession(
        session_id="sess-mid-fb-2",
        udid="udid-ios27-b",
        post_media=lambda _b: True,  # type: ignore[return-value]
        poll_media=lambda: [],
        report_status=lambda _st, _msg: None,
    )
    s2._ports = _FakePorts()
    fake_cd_sess = _FakeSharedSession()
    fake_cd_ctrl = CoreDeviceController(fake_cd_sess)  # type: ignore[arg-type]
    s2._cd_session = fake_cd_sess  # type: ignore[assignment]
    s2._cd_ctrl = fake_cd_ctrl
    s2._wda = fake_cd_ctrl
    s2._video_mode = "hevc"
    monkeypatch.setattr(s2, "_start_mjpeg", lambda _conn: mjpeg_starts.append("s2"))

    res = s2._handle_stream_command({"t": "stream.configure", "provider": "mjpeg"})
    assert res["ok"] is True
    deadline = time.monotonic() + 3.0
    while "s2" not in mjpeg_starts and time.monotonic() < deadline:
        time.sleep(0.05)
    assert "sess-mid-fb-2" in wda_boots
    assert "s2" in mjpeg_starts
    assert s2.control_backend == "wda"
    s2.stop()
