"""Regression tests for Wave 1 & 3 remote/WebRTC/iOS/runner fixes."""

from __future__ import annotations

import asyncio
import json
import struct
import threading
import time
from types import SimpleNamespace
from typing import Any

import pytest


# ---------------------------------------------------------------------------
# P1-6: PeerManager.get_or_create() must NOT hold self._lock across run_sync()
# ---------------------------------------------------------------------------
def test_p1_6_peer_manager_get_or_create_does_not_hold_lock_during_run_sync(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from autopilot_platform.runner.remote.android.webrtc import peer_manager as pm_mod

    monkeypatch.setattr(pm_mod, "_AIORTC_OK", True)
    mgr = pm_mod.PeerManager()
    lock_was_free = False

    class _FakeSession:
        def __init__(self, sid: str) -> None:
            self.sid = sid
            self.device_id: str | None = None

        def detach_video_source(self) -> None:
            pass

        async def close(self) -> None:
            pass

    class _FakeRunner:
        def run_sync(self, coro: Any, timeout: float = 10.0) -> Any:
            nonlocal lock_was_free
            # If PeerManager._lock were held, acquiring it non-blocking would fail.
            acquired = mgr._lock.acquire(blocking=False)
            if acquired:
                mgr._lock.release()
            lock_was_free = acquired
            coro.close()
            return _FakeSession("s1")

    mgr._runner = _FakeRunner()  # type: ignore[assignment]
    sess = mgr.get_or_create("s1", "dev-1")
    assert lock_was_free is True
    assert sess.device_id == "dev-1"
    assert mgr.get("s1", "dev-1") is sess


# ---------------------------------------------------------------------------
# P1-7: PeerSession.send_adb / send_input schedule via runner.call_soon()
# ---------------------------------------------------------------------------
def test_p1_7_peer_session_send_schedules_via_call_soon() -> None:
    from autopilot_platform.runner.remote.android.webrtc.peer_manager import PeerSession

    scheduled: list[Any] = []
    sent_payloads: list[str] = []

    class _FakeChannel:
        readyState = "open"

        def send(self, data: str) -> None:
            sent_payloads.append(data)

    class _FakeRunner:
        def call_soon(self, fn: Any, *args: Any) -> None:
            scheduled.append((fn, args))

    sess = PeerSession.__new__(PeerSession)
    sess.sid = "s-test"
    sess.runner = _FakeRunner()  # type: ignore[assignment]
    sess.adb_channel = _FakeChannel()
    sess.input_channel = _FakeChannel()

    assert sess.send_adb({"t": "clipboard.get"}) is True
    assert sess.send_input({"t": "touch", "x": 10, "y": 20}) is True
    # Must not have called channel.send synchronously before loop executes.
    assert sent_payloads == []
    assert len(scheduled) == 2

    # Simulate loop executing scheduled callbacks.
    for fn, args in scheduled:
        fn(*args)
    assert len(sent_payloads) == 2
    assert json.loads(sent_payloads[0])["t"] == "clipboard.get"
    assert json.loads(sent_payloads[1])["t"] == "touch"

    # If channel closes before loop callback executes, callback must not send.
    scheduled.clear()
    sent_payloads.clear()
    assert sess.send_input({"t": "back"}) is True
    sess.input_channel.readyState = "closed"
    for fn, args in scheduled:
        fn(*args)
    assert sent_payloads == []


# ---------------------------------------------------------------------------
# P1-9 + P3-2: iOS HEVC parameter-set change rebuilds hvcC & throttles PLI
# ---------------------------------------------------------------------------
def test_p1_9_hevc_sps_pps_change_rebuilds_hvcc_and_throttles_pli(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sys
    import types

    from autopilot_platform.runner.remote.ios import hevc_stream as mod

    # Stub pymobiledevice3 screen_stream helpers
    def _fake_depacketize(payload: bytes, _fu: bytearray, out: list[bytes]) -> None:
        out.append(payload)

    def _fake_codec_str(sps: bytes) -> str:
        return f"hvc1.{sps[-1]}"

    def _fake_hvcc(vps: bytes, sps: bytes, pps: bytes) -> bytes:
        return b"HVCC:" + vps[-1:] + sps[-1:] + pps[-1:]

    fake_screen_stream = types.ModuleType(
        "pymobiledevice3.remote.core_device.screen_stream"
    )
    fake_screen_stream.depacketize_hevc = _fake_depacketize  # type: ignore[attr-defined]
    fake_screen_stream.hevc_codec_string_from_sps = _fake_codec_str  # type: ignore[attr-defined]
    fake_screen_stream.hevc_decoder_configuration_record = _fake_hvcc  # type: ignore[attr-defined]
    monkeypatch.setitem(
        sys.modules,
        "pymobiledevice3.remote.core_device.screen_stream",
        fake_screen_stream,
    )

    def _rtp(seq: int, payload: bytes, *, marker: bool = False, ssrc: int = 0x11223344) -> bytes:
        b1 = (0x80 if marker else 0x00) | 96
        return struct.pack("!BBHII", 0x80, b1, seq & 0xFFFF, 0, ssrc) + payload

    # HEVC NAL header: ((nal_type & 0x3F) << 1)
    def _nal(nal_type: int, tag: int) -> bytes:
        return bytes([(nal_type & 0x3F) << 1, 0x01, tag])

    packets = [
        # Initial keyframe (VPS=1, SPS=1, PPS=1, IDR=19)
        _rtp(1, _nal(32, 1)),
        _rtp(2, _nal(33, 1)),
        _rtp(3, _nal(34, 1)),
        _rtp(4, _nal(19, 1), marker=True),
        # Burst RTP sequence gaps (5 missing -> 6, 7 missing -> 8, 9 missing -> 10)
        _rtp(6, _nal(1, 2)),
        _rtp(8, _nal(1, 3)),
        _rtp(10, _nal(1, 4), marker=True),
        # Rotation/resolution change: new SPS=2, PPS=2 + IDR
        _rtp(11, _nal(33, 2)),
        _rtp(12, _nal(34, 2)),
        _rtp(13, _nal(19, 2), marker=True),
    ]

    pli_sent: list[bytes] = []

    class _FakeTransport:
        def __init__(self, pkts: list[bytes], stop_ev: threading.Event) -> None:
            self._pkts = list(pkts)
            self._stop = stop_ev

        async def recv(self) -> bytes:
            if not self._pkts:
                self._stop.set()
                await asyncio.sleep(0)
                return b""
            return self._pkts.pop(0)

        async def sendto(self, data: bytes, _host: str, _port: int) -> None:
            pli_sent.append(data)

    stream = mod.IosHevcStream("udid-test")
    transport = _FakeTransport(packets, stream._stop)
    asyncio.run(stream._recv_loop(transport, ("127.0.0.1", 5000), 100, 200))

    u1 = stream.read(timeout=0.1)
    u2 = stream.read(timeout=0.1)
    assert u1 is not None and u2 is not None
    assert u1.keyframe is True
    assert u1.codec_string == "hvc1.1"
    assert u1.description == b"HVCC:\x01\x01\x01"

    # Second keyframe must have rebuilt codec_string & hvcC description + reset=True
    assert u2.keyframe is True
    assert u2.reset is True
    assert u2.codec_string == "hvc1.2"
    assert u2.description == b"HVCC:\x01\x02\x02"

    # Burst packet loss across 3 gaps in <200ms should throttle PLIs (at most 1 PLI)
    assert len(pli_sent) == 1


# ---------------------------------------------------------------------------
# P1-10: scrcpyclients.peek_client() must not leak duplicate lifecycle listeners
# ---------------------------------------------------------------------------
def test_p1_10_peek_client_deduplicates_lifecycle_listeners(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from autopilot_platform.runner.remote.android import scrcpyclients

    class _FakeClient:
        alive = True

        def __init__(self) -> None:
            self.added: list[tuple[str, Any]] = []

        def add_listener(self, ev: str, cb: Any) -> None:
            self.added.append((ev, cb))

    fake = _FakeClient()
    monkeypatch.setitem(scrcpyclients._clients, "dev-p1-10", fake)

    for _ in range(10):
        assert scrcpyclients.peek_client("dev-p1-10") is fake

    # Only 1 init + 1 disconnect listener should ever be attached.
    assert len(fake.added) == 2


# ---------------------------------------------------------------------------
# P1-11: DeviceRemoteSocketHub concurrent broadcast with slow-peer timeout
# ---------------------------------------------------------------------------
def test_p1_11_socket_hub_broadcast_concurrent_and_evicts_slow_peer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from autopilot_platform.platform.services.remote import hub as hub_mod

    monkeypatch.setattr(hub_mod, "_PEER_SEND_TIMEOUT_S", 0.1)
    socket_hub = hub_mod.DeviceRemoteSocketHub()

    fast_received: list[bytes] = []
    fast_json: list[dict[str, Any]] = []

    class _FastWs:
        async def accept(self) -> None:
            pass

        async def send_bytes(self, data: bytes) -> None:
            fast_received.append(data)

        async def send_json(self, msg: dict[str, Any]) -> None:
            fast_json.append(msg)

    class _StalledWs:
        async def accept(self) -> None:
            pass

        async def send_bytes(self, _data: bytes) -> None:
            await asyncio.sleep(5.0)

        async def send_json(self, _msg: dict[str, Any]) -> None:
            await asyncio.sleep(5.0)

    async def _run() -> None:
        s_fast = await socket_hub.connect(
            "sess-1", _FastWs(), role="browser", participant_id="p1", connection_id="c1"  # type: ignore[arg-type]
        )
        s_slow = await socket_hub.connect(
            "sess-1", _StalledWs(), role="browser", participant_id="p2", connection_id="c2"  # type: ignore[arg-type]
        )
        t0 = time.monotonic()
        sent = await socket_hub.broadcast_bytes("sess-1", b"frame-1", target_role="browser")
        elapsed = time.monotonic() - t0
        assert sent == 1
        assert fast_received == [b"frame-1"]
        assert elapsed < 0.8
        # Slow peer must have been evicted; fast peer remains connected.
        assert socket_hub.connected_browser_participant_ids("sess-1") == frozenset({"p1"})

        # Re-add a stalled peer and verify JSON broadcast also evicts it cleanly.
        await socket_hub.connect(
            "sess-1", _StalledWs(), role="browser", participant_id="p3", connection_id="c3"  # type: ignore[arg-type]
        )
        sent_j = await socket_hub.broadcast(
            "sess-1", {"t": "ping"}, target_role="browser"
        )
        assert sent_j == 1
        assert fast_json == [{"t": "ping"}]
        assert socket_hub.connected_browser_participant_ids("sess-1") == frozenset({"p1"})
        socket_hub.disconnect("sess-1", s_fast)
        socket_hub.disconnect("sess-1", s_slow)

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# P1-12: input_dispatch WdaClient guard when touch_state.streaming_active is True
# ---------------------------------------------------------------------------
def test_p1_12_wda_client_touch_event_guard_falls_back_cleanly() -> None:
    from autopilot_platform.runner.remote.ios.input_dispatch import (
        TouchState,
        dispatch_input,
    )

    taps: list[tuple[float, float]] = []

    class _FakeWdaClient:
        # No backend_name="coredevice", no touch_event method
        def tap(self, x: float, y: float) -> None:
            taps.append((x, y))

    state = TouchState()
    state.streaming_active = True
    state.last_stream_pt = (50.0, 60.0)
    wda = _FakeWdaClient()

    # Should NOT raise AttributeError on wda.touch_event; should reset streaming_active
    # and fall through to WDA touch state machine (down -> up -> tap).
    dispatch_input(
        wda,
        {"t": "touch", "action": 0, "x": 100, "y": 200},
        touch_state=state,
        display_w=390,
        display_h=844,
        device_w=390,
        device_h=844,
    )
    assert state.streaming_active is False
    dispatch_input(
        wda,
        {"t": "touch", "action": 1, "x": 100, "y": 200},
        touch_state=state,
        display_w=390,
        display_h=844,
        device_w=390,
        device_h=844,
    )
    assert len(taps) == 1


# ---------------------------------------------------------------------------
# P1-8 + P2-10: RemoteSessionHub.sync() serialization & per-UDID teardown wait
# ---------------------------------------------------------------------------
def test_p1_8_p2_10_hub_sync_waits_for_udid_teardown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from autopilot_platform.runner.remote.hub import RemoteSessionHub

    hub = RemoteSessionHub()
    order: list[str] = []

    class _SlowStopSession:
        def __init__(self, sid: str, udid: str) -> None:
            self.session_id = sid
            self.udid = udid
            self.remote_channels = SimpleNamespace(close=lambda: order.append(f"close:{sid}"))

        def is_alive(self) -> bool:
            return True

        def start(self) -> None:
            order.append(f"start:{self.session_id}")

        def stop(self) -> None:
            time.sleep(0.15)
            order.append(f"stop:{self.session_id}")

    def _fake_spawn(_client: Any, sid: str, udid: str, _platform: str, **_kw: Any) -> Any:
        return _SlowStopSession(sid, udid)

    monkeypatch.setattr(hub, "_spawn", _fake_spawn)

    class _FakeClient:
        def __init__(self, cmds: list[dict[str, Any]]) -> None:
            self.cmds = cmds

        def list_remote_commands(self, _rid: str = "") -> list[dict[str, Any]]:
            return list(self.cmds)

    c1 = _FakeClient([{"session_id": "s1", "udid": "u1", "platform": "ios", "status": "pending"}])
    hub.sync(c1, runner_id="r1")  # type: ignore[arg-type]

    # Replace s1 with s2 on the SAME udid u1
    c2 = _FakeClient([{"session_id": "s2", "udid": "u1", "platform": "ios", "status": "pending"}])
    hub.sync(c2, runner_id="r1")  # type: ignore[arg-type]

    # s1 stop + close must finish BEFORE s2 start
    assert order.index("stop:s1") < order.index("start:s2")
    assert order.index("close:s1") < order.index("start:s2")
