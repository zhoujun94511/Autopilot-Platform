"""RTCPeerConnection lifecycle manager keyed by (browser sid, device id).

One PC per ``(sid, device_id)`` pair. A single browser tab (sid) can now
hold multiple PeerSessions — one per device it's streaming concurrently.
Each PC owns:
- a video sender bound to a :class:`RawH264Track`, fed by an
  ``EVENT_H264`` listener on the scrcpy client;
- an "input"  DataChannel (unreliable, unordered)  →  control socket
- an "adb"    DataChannel (reliable,   ordered)    →  clipboard / file push

The manager is sync-friendly (all public methods take ``sid``, ``device_id``,
SDP/ICE dicts) but internally schedules work on the shared
:class:`AsyncRunner`.

External interface
------------------
``handle_offer(sid, device_id, sdp_offer)``      → ``answer_dict``
``handle_ice(sid, device_id, candidate_dict)``   → ``None``
``close(sid, device_id=None)``                   → ``None`` (None ⇒ close all for sid)
``attach_video_source(sid, device_id, client)``  → ``None``
``detach_video_source(sid, device_id)``          → ``None``

The signaling layer (:mod:`api.webrtc`) is the only caller. The tab-wide
``close(sid)`` form is reserved for the ``disconnect`` event — every other
operation requires a concrete ``device_id``.
"""

from __future__ import annotations

import asyncio
import importlib
import json
import logging
import threading
from typing import Any, Callable, Dict, NamedTuple, NoReturn, Optional, Tuple

from autopilot_platform.runner.remote.android.scrcpyconst import EVENT_H264

from .async_runner import AsyncRunner, get_runner

_log = logging.getLogger(__name__)


class PeerSessionCallbacks(NamedTuple):
    """PeerSession 对外回调快照（重协商迁移用）。"""

    on_input_message: Optional[Callable[[str], None]]
    on_adb_message: Optional[Callable[[Any], None]]
    on_ice_local: Optional[Callable[[Dict[str, Any]], None]]
    on_closed: Optional[Callable[[str], None]]
    on_input_open: Optional[Callable[[], None]]


def _has_parameter_sets(annexb: bytes) -> bool:
    """Return True if the Annex-B blob already contains an SPS or PPS NAL.

    Scans for start codes (00 00 00 01 or 00 00 01) and inspects the first
    byte of each NAL — bits 0–4 are the NAL unit type. 7 = SPS, 8 = PPS.
    Bounded by ~64 bytes worth of scanning in practice since parameter sets,
    if present, sit at the front of the frame. We early-exit on first hit.
    """
    if not annexb:
        return False
    n = len(annexb)
    i = 0
    # Cap the search to a generous prefix so we don't walk huge IDR payloads.
    end = min(n, 256)
    while i + 3 <= end:
        if annexb[i] == 0 and annexb[i + 1] == 0:
            if annexb[i + 2] == 1:
                payload = i + 3
            elif i + 4 <= end and annexb[i + 2] == 0 and annexb[i + 3] == 1:
                payload = i + 4
            else:
                i += 1
                continue
            if payload < n:
                t = annexb[payload] & 0x1F
                if t in (7, 8):
                    return True
            i = payload
            continue
        i += 1
    return False


def _aiortc_missing(*_args: Any, **_kwargs: Any) -> NoReturn:
    raise RuntimeError(
        "aiortc unavailable: 无法加载执行节点的 Android WebRTC 依赖。"
        '请在 Runner 的 Python 环境和 Autopilot-Platform 根目录执行 python -m pip install -e ".[runner_remote]"，'
        "重启 Runner 后重新连接。"
    )


# 显式声明为 Any：aiortc 属 runner_remote extra，未安装时 IDE 不应把这些名字
# 解析成本地桩类并对 pc.on / pc.createDataChannel 等报「未解析的特性引用」。
RTCConfiguration: Any = _aiortc_missing
RTCIceServer: Any = _aiortc_missing
RTCIceCandidate: Any = _aiortc_missing
RTCPeerConnection: Any = _aiortc_missing
RTCSessionDescription: Any = _aiortc_missing
candidate_from_sdp: Any = _aiortc_missing

try:
    _aiortc = importlib.import_module("aiortc")
    RTCConfiguration = _aiortc.RTCConfiguration
    RTCIceServer = _aiortc.RTCIceServer
    RTCIceCandidate = _aiortc.RTCIceCandidate
    RTCPeerConnection = _aiortc.RTCPeerConnection
    RTCSessionDescription = _aiortc.RTCSessionDescription
    candidate_from_sdp = importlib.import_module("aiortc.sdp").candidate_from_sdp
    _AIORTC_OK = True
except ImportError as _exc:
    _log.info("aiortc unavailable, PeerManager in stub mode: %s", _exc)
    _AIORTC_OK = False


class PeerSession:
    """One PC + its bound tracks/channels + scrcpy listener wiring."""

    def __init__(
        self,
        sid: str,
        runner: AsyncRunner,
        ice_servers: list[dict[str, Any]] | None = None,
    ) -> None:
        if not _AIORTC_OK:
            _aiortc_missing()
        self.sid = sid
        self.runner = runner
        rtc_ice_servers = [
            RTCIceServer(
                urls=item.get("urls") or [],
                username=str(item.get("username") or "") or None,
                credential=str(item.get("credential") or "") or None,
            )
            for item in list(ice_servers or [])
            if item.get("urls")
        ]
        self.pc: Any = RTCPeerConnection(
            RTCConfiguration(iceServers=rtc_ice_servers)
        )
        self.device_id: Optional[str] = None
        self.video_track: Any = None
        self.input_channel: Any = None
        self.adb_channel: Any = None
        self._scrcpy_listener: Optional[Callable[[bytes], None]] = None
        self._scrcpy_client: Any = None
        self._on_input_message: Optional[Callable[[str], None]] = None
        self._on_adb_message: Optional[Callable[[Any], None]] = None
        self._on_ice_local: Optional[Callable[[Dict[str, Any]], None]] = None
        self._on_closed: Optional[Callable[[str], None]] = None
        self._on_input_open: Optional[Callable[[], None]] = None
        self._bitrate_ctrl: Any = None
        self._lock = threading.Lock()

        @self.pc.on("connectionstatechange")
        async def _on_state() -> None:
            state = self.pc.connectionState
            _log.info("[%s] PC state=%s", self.sid, state)
            if state in ("failed", "closed", "disconnected"):
                if self._on_closed:
                    self._on_closed(state)

        @self.pc.on("icecandidate")
        async def _on_ice(event: Any) -> None:
            cand = getattr(event, "candidate", None)
            if cand is None or self._on_ice_local is None:
                return
            self._on_ice_local({
                "candidate": cand.to_sdp() if hasattr(cand, "to_sdp") else str(cand),
                "sdpMid": getattr(cand, "sdpMid", None),
                "sdpMLineIndex": getattr(cand, "sdpMLineIndex", None),
            })

    # ----- callbacks setup -----
    def on_local_ice(self, cb: Callable[[Dict[str, Any]], None]) -> None:
        self._on_ice_local = cb

    def on_closed(self, cb: Callable[[str], None]) -> None:
        self._on_closed = cb

    def on_input_message(self, cb: Callable[[str], None]) -> None:
        self._on_input_message = cb

    def on_adb_message(self, cb: Callable[[Any], None]) -> None:
        self._on_adb_message = cb

    def on_input_open(self, cb: Callable[[], None]) -> None:
        self._on_input_open = cb

    def input_channel_ready(self) -> bool:
        channel = self.input_channel
        return channel is not None and getattr(channel, "readyState", "") == "open"

    def has_scrcpy_source(self) -> bool:
        return self._scrcpy_client is not None

    def snapshot_callbacks(self) -> PeerSessionCallbacks:
        return PeerSessionCallbacks(
            on_input_message=self._on_input_message,
            on_adb_message=self._on_adb_message,
            on_ice_local=self._on_ice_local,
            on_closed=self._on_closed,
            on_input_open=self._on_input_open,
        )

    def restore_callbacks(self, saved: PeerSessionCallbacks) -> None:
        if saved.on_input_message is not None:
            self.on_input_message(saved.on_input_message)
        if saved.on_adb_message is not None:
            self.on_adb_message(saved.on_adb_message)
        if saved.on_ice_local is not None:
            self.on_local_ice(saved.on_ice_local)
        if saved.on_closed is not None:
            self.on_closed(saved.on_closed)
        if saved.on_input_open is not None:
            self.on_input_open(saved.on_input_open)
        if saved.on_input_open is not None and self.input_channel_ready():
            saved.on_input_open()

    def _send_on_channel(self, channel: Any, payload: dict[str, Any]) -> bool:
        if channel is None or getattr(channel, "readyState", "") != "open":
            return False
        text = json.dumps(payload, ensure_ascii=False)

        def _do_send() -> None:
            if getattr(channel, "readyState", "") != "open":
                return
            try:
                channel.send(text)
            except (RuntimeError, ValueError, OSError, AttributeError) as exc:
                _log.debug("[%s] DataChannel send error: %s", self.sid, exc)

        call_soon = getattr(self.runner, "call_soon", None)
        if callable(call_soon):
            try:
                call_soon(_do_send)
                return True
            except RuntimeError:
                return False
        _do_send()
        return True

    def send_adb(self, payload: dict[str, Any]) -> bool:
        return self._send_on_channel(self.adb_channel, payload)

    def send_input(self, payload: dict[str, Any]) -> bool:
        return self._send_on_channel(self.input_channel, payload)

    # ----- async core -----
    async def _setup_tracks_and_channels(self, *, readonly: bool = False) -> None:
        rtp_sender_cls = importlib.import_module("aiortc").RTCRtpSender

        from .video_track import ScrcpyVideoTrack

        self.video_track = ScrcpyVideoTrack()
        transceiver = self.pc.addTransceiver(self.video_track, direction="sendonly")  # type: ignore[arg-type]
        # Force H.264 codec preference. aiortc's default SDP offer/answer puts
        # VP8 first, and Chrome happily accepts VP8 — at which point the
        # browser tries to decode our raw H.264 bytes as VP8 and drops every
        # frame ("framesDropped == framesReceived"). Pin the negotiation to
        # H.264 so the browser's H.264 hardware decoder gets the packets.
        caps = rtp_sender_cls.getCapabilities("video")
        if caps is not None:
            h264 = [c for c in caps.codecs if c.mimeType.lower() == "video/h264"]
            if h264:
                try:
                    transceiver.setCodecPreferences(h264)
                    _log.info("[%s] forced H.264 codec preference", self.sid)
                except (ValueError, AttributeError) as exc:
                    _log.warning("[%s] setCodecPreferences failed: %s", self.sid, exc)

        if readonly:
            # 旁观只收视频；控制/adb 走 Platform ACL，避免 P2P DataChannel 绕过只读。
            return

        self.input_channel = self.pc.createDataChannel(
            "input",
            ordered=False,
            maxRetransmits=0,
        )
        self.adb_channel = self.pc.createDataChannel("adb", ordered=True)

        @self.input_channel.on("open")
        def _on_input_open() -> None:
            _log.info("[%s] input DataChannel open", self.sid)
            if self._on_input_open:
                self._on_input_open()

        @self.input_channel.on("message")
        def _on_input(msg: Any) -> None:
            if self._on_input_message and isinstance(msg, (str, bytes)):
                self._on_input_message(msg if isinstance(msg, str) else msg.decode("utf-8", "ignore"))

        @self.adb_channel.on("message")
        def _on_adb(msg: Any) -> None:
            if self._on_adb_message:
                self._on_adb_message(msg)

    async def handle_offer(self, sdp: str, *, readonly: bool = False) -> Dict[str, str]:
        import time as _time

        from ..cold_start_trace import get_active

        trace = get_active()
        t0 = _time.monotonic()
        await self._setup_tracks_and_channels(readonly=readonly)
        if trace is not None:
            trace.mark(
                "webrtc.setup_tracks.ok",
                elapsed_ms=int((_time.monotonic() - t0) * 1000),
            )
        t_sdp = _time.monotonic()
        await self.pc.setRemoteDescription(RTCSessionDescription(sdp=sdp, type="offer"))
        if trace is not None:
            trace.mark(
                "webrtc.set_remote_desc.ok",
                elapsed_ms=int((_time.monotonic() - t_sdp) * 1000),
            )
        t_ans = _time.monotonic()
        answer = await self.pc.createAnswer()
        await self.pc.setLocalDescription(answer)
        if trace is not None:
            trace.mark(
                "webrtc.create_answer.ok",
                elapsed_ms=int((_time.monotonic() - t_ans) * 1000),
            )
        # NOTE: SDP munging (b=AS + x-google-* hints, as done by
        # hqw700/ScrcpyOverWebRTC) is intentionally NOT applied here.
        # That munging is meaningful in their server-offer / browser-answer
        # flow — the browser's own libwebrtc honours the Google hints when
        # it is the sender. Our direction is reversed (browser offers,
        # aiortc answers), aiortc ignores ``x-google-*``, and adding the
        # extra fmtp params has been observed to break Chrome's H.264
        # decode (frames received but never decoded, RTCP PLI loop).
        # Bandwidth control lives in scrcpy's encoder; ``/api/reconfigure``
        # is the supported knob.
        return {"sdp": self.pc.localDescription.sdp, "type": self.pc.localDescription.type}

    async def add_ice(self, candidate: Dict[str, Any]) -> None:
        cand_str = candidate.get("candidate")
        if not cand_str:
            return
        try:
            cand = candidate_from_sdp(cand_str.split(":", 1)[1] if cand_str.startswith("candidate:") else cand_str)
            cand.sdpMid = candidate.get("sdpMid")
            cand.sdpMLineIndex = candidate.get("sdpMLineIndex")
            await self.pc.addIceCandidate(cand)
        except (ValueError, RuntimeError, AttributeError) as exc:
            _log.warning("[%s] addIceCandidate failed: %s", self.sid, exc)

    async def close(self) -> None:
        if self._bitrate_ctrl is not None:
            try:
                await self._bitrate_ctrl.stop()
            except (RuntimeError, asyncio.CancelledError):
                pass
            self._bitrate_ctrl = None
        try:
            await self.pc.close()
        except (RuntimeError, AttributeError) as exc:
            _log.warning("[%s] pc.close error: %s", self.sid, exc)

    async def enable_adaptive_bitrate(self, initial_bps: int, on_target_bps: Callable[[int], None]) -> None:
        from .bitrate_controller import BitrateController

        if self._bitrate_ctrl is not None:
            await self._bitrate_ctrl.stop()
        self._bitrate_ctrl = BitrateController(
            self.pc,
            initial_bps=initial_bps,
            on_change=on_target_bps,
            device_id=self.device_id,
        )
        self._bitrate_ctrl.start()

    async def disable_adaptive_bitrate(self) -> None:
        if self._bitrate_ctrl is None:
            return
        await self._bitrate_ctrl.stop()
        self._bitrate_ctrl = None

    # ----- scrcpy listener wiring (called from the request-handling thread) -----
    def attach_video_source(
        self, scrcpy_client: Any, *, request_keyframe: bool = True
    ) -> None:
        """Subscribe the track to the scrcpy client's raw H.264 Annex-B stream.

        Replays the cached SPS+PPS+IDR bootstrap (if any) to the track *before*
        the live listener is registered, so the browser has parameter sets
        when the next live frame arrives — no decoder stall, no waiting for
        scrcpy's next periodic keyframe.
        """
        with self._lock:
            if self._scrcpy_client is scrcpy_client:
                return
            if self._scrcpy_client is not None:
                self.detach_video_source()

            track = self.video_track
            bootstrap_done = [False]    # closure-mutable flag
            # Diagnostic counter — proves the listener is actually getting
            # called for THIS session post-attach. Pairs with the frontend
            # "boot trace" to spot the case where post-refresh the new PC
            # is alive but no frames arrive at it (silent track stall).
            frame_count = [0]
            sid_local = self.sid

            def _try_push_bootstrap() -> bool:
                """Idempotent: push SPS+PPS+IDR to the track once the scrcpy
                cache has all three NALs. Called from the listener on every
                early frame so cold-start (cache empty at attach time)
                eventually delivers a bootstrap exactly once.

                Returns True iff this call was the one that performed the
                push — used by the listener to suppress the duplicate IDR
                push that would otherwise follow.
                """
                if bootstrap_done[0] or track is None:
                    return False
                blob = scrcpy_client.get_h264_bootstrap()
                if not blob:
                    return False
                track.push_bootstrap(blob)
                bootstrap_done[0] = True
                _log.info("[%s] sent H.264 bootstrap (%d bytes)", self.sid, len(blob))
                return True

            # NO eager bootstrap push — see ``_listener`` below for the
            # full reasoning. tl;dr: on refresh attach, the cached IDR
            # is STALE (from before refresh) and the live frames coming
            # next are P-frames that reference the encoder's current
            # state, not the cached IDR. Pushing stale bootstrap then
            # live P-frames gives the decoder garbage references.
            # Instead, we wait for the FIRST IDR after attach and push
            # bootstrap from THAT (cache is updated before listener
            # fires, so the blob will contain the fresh IDR bytes).
            attach_idr_seen = [False]

            def _listener(annexb: bytes, pts_us: int, is_keyframe: bool) -> None:
                if track is None:
                    return
                # Log the first 3 frames + every 60th after, so we can
                # spot a listener that stops getting called (or never gets
                # called) after a page-refresh re-attach. INFO-level so it
                # shows in default backend output without --verbose-logs.
                frame_count[0] += 1
                fc = frame_count[0]
                if fc <= 3 or fc % 60 == 0:
                    _log.info(
                        "[%s] H264 frame #%d (keyframe=%s, len=%d)",
                        sid_local, fc, is_keyframe, len(annexb),
                    )
                # Until we've seen the first IDR after THIS attach, drop
                # everything. P-frames before our anchor IDR reference
                # frames the decoder doesn't have (the encoder is mid -
                # stream from a previous session), so feeding them to
                # the browser produces garbage pixels — visually black,
                # but ``requestVideoFrameCallback`` still fires for each
                # one. ``reset_video`` (issued after add_listener below)
                # forces scrcpy to emit a fresh IDR within ~50 ms so
                # this drop window is short on refresh; on cold start
                # the natural startup IDR arrives within one frame.
                if not attach_idr_seen[0]:
                    if not is_keyframe:
                        return
                    attach_idr_seen[0] = True
                    # First IDR after attach: scrcpy already updated its
                    # ``_last_keyframe_chunk`` cache with these very
                    # bytes BEFORE calling us (see core.py
                    # __process_h264_frame ordering). So
                    # ``_try_push_bootstrap`` now returns a clean
                    # SPS+PPS+freshIDR blob — push it as the dedicated
                    # bootstrap packet and suppress the duplicate
                    # push_frame for this same IDR (sending the IDR
                    # twice — once via bootstrap, once via the live
                    # queue — confuses the decoder's reference state).
                    if _try_push_bootstrap():
                        return
                    # Fallback (parameter sets cache missing for some
                    # reason): fall through and push the IDR as a live
                    # frame; the ``if is_keyframe and not
                    # _has_parameter_sets`` branch below will prepend
                    # SPS+PPS if it can.
                # For every IDR (except the one we just suppressed above),
                # prepend cached SPS+PPS unless they are already present in
                # the frame bytes. Scrcpy emits parameter sets exactly once
                # (as a config packet) and never re-prefixes subsequent
                # keyframes — so without this, the browser decoder cannot
                # recover from mid-stream desync (packet loss, GPU stall,
                # tab background → foreground) and freezes until the
                # connection is rebuilt. Splicing SPS+PPS in front of every
                # IDR makes each keyframe self-decodable.
                payload = annexb
                if is_keyframe and not _has_parameter_sets(payload):
                    ps = scrcpy_client.get_h264_parameter_sets()
                    if ps:
                        payload = ps + payload
                track.push_frame(payload, pts_us, is_keyframe)

            scrcpy_client.add_listener(EVENT_H264, _listener)
            self._scrcpy_listener = _listener
            self._scrcpy_client = scrcpy_client
            _log.info("[%s] attached to scrcpy client %s", self.sid, id(scrcpy_client))

            # Force a fresh IDR right after attach. With
            # ``i-frame-interval=2``, the natural cadence of IDRs is
            # one every ~2 seconds — so without this, a refresh-attach
            # joining mid-cycle would drop ~2 seconds of P-frames (see
            # listener's ``attach_idr_seen`` gate) before the picture
            # painted anything. ``reset_video`` (opcode 17) cuts that
            # window to ~50 ms. One-shot per attach, well below the
            # 30/sec storm-warn threshold in control.py.
            try:
                ctl = getattr(scrcpy_client, "control", None)
                if request_keyframe and ctl is not None:
                    ctl.reset_video()
                    _log.info("[%s] requested fresh IDR via reset_video", self.sid)
            except (OSError, AttributeError, RuntimeError) as reset_exc:
                _log.debug("[%s] reset_video request failed: %s", self.sid, reset_exc)

    def detach_video_source(self) -> None:
        with self._lock:
            if self._scrcpy_client is None or self._scrcpy_listener is None:
                return
            try:
                self._scrcpy_client.remove_listener(EVENT_H264, self._scrcpy_listener)
            except (KeyError, ValueError, AttributeError) as exc:
                _log.warning("[%s] detach listener error: %s", self.sid, exc)
            self._scrcpy_listener = None
            self._scrcpy_client = None



class PeerManager:
    """Thread-safe registry of PeerSessions keyed by ``(sid, device_id)``.

    A single browser tab (sid) can hold multiple PeerSessions, one per
    device it's concurrently streaming.
    """

    def __init__(self) -> None:
        self._sessions: Dict[Tuple[str, str], PeerSession] = {}
        self._lock = threading.Lock()
        self._runner: Optional[AsyncRunner] = None
        self._offer_busy: set[tuple[str, str]] = set()

    def runner(self) -> AsyncRunner:
        if self._runner is None:
            self._runner = get_runner()
        return self._runner

    def _in_runner_loop(self) -> bool:
        runner = self.runner()
        checker = getattr(runner, "is_loop_thread", None)
        if callable(checker):
            return bool(checker())
        runner_thread = getattr(runner, "_thread", None)
        if runner_thread is not None and threading.current_thread() is runner_thread:
            return True
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            return False
        runner_loop = getattr(runner, "_loop", None)
        return runner_loop is not None and running is runner_loop

    @staticmethod
    def _consume_task_error(task: "asyncio.Task[Any]") -> None:
        try:
            exc = task.exception()
        except asyncio.CancelledError:
            return
        if exc is not None:
            _log.warning("async peer task error: %s", exc)

    def get_or_create(
        self,
        sid: str,
        device_id: str,
        *,
        ice_servers: list[dict[str, Any]] | None = None,
    ) -> PeerSession:
        if not _AIORTC_OK:
            _aiortc_missing()
        if not device_id:
            raise ValueError("device_id required")
        key = (sid, device_id)
        with self._lock:
            sess = self._sessions.get(key)
            if sess is not None:
                return sess
        # PeerSession constructs an RTCPeerConnection, which needs the
        # asyncio loop in the runner thread. Never hold self._lock across
        # run_sync() to avoid AB-BA deadlocks with loop-thread callbacks.
        new_sess = self.runner().run_sync(
            self._make_session(sid, ice_servers),
            timeout=30.0,
        )
        new_sess.device_id = device_id
        with self._lock:
            existing = self._sessions.get(key)
            if existing is None:
                self._sessions[key] = new_sess
                return new_sess
        self._teardown(new_sess)
        return existing

    async def _make_session(
        self,
        sid: str,
        ice_servers: list[dict[str, Any]] | None = None,
    ) -> PeerSession:
        return PeerSession(sid, self.runner(), ice_servers)

    def get(self, sid: str, device_id: str) -> Optional[PeerSession]:
        return self._sessions.get((sid, device_id))

    def handle_offer(
        self,
        sid: str,
        device_id: str,
        sdp: str,
        *,
        readonly: bool = False,
    ) -> Dict[str, str]:
        key = (sid, device_id)
        with self._lock:
            if key in self._offer_busy:
                busy = self.get(sid, device_id)
                local = (
                    getattr(getattr(busy, "pc", None), "localDescription", None)
                    if busy is not None
                    else None
                )
                if local is not None and getattr(local, "sdp", None):
                    _log.info("[%s] handle_offer busy — return cached answer", sid)
                    return {
                        "sdp": str(local.sdp),
                        "type": str(getattr(local, "type", "answer") or "answer"),
                    }
                _log.info("[%s] handle_offer busy — skip duplicate offer", sid)
                return {}
            self._offer_busy.add(key)
        try:
            existing = self.get(sid, device_id)
            saved_callbacks = PeerSessionCallbacks(None, None, None, None, None)
            if existing is not None:
                state = str(getattr(existing.pc, "connectionState", "") or "")
                has_remote = getattr(existing.pc, "remoteDescription", None) is not None
                # 新 offer = 全量重协商：旧 PC 已建立或已坏则先拆（对齐 scrcpy 刷新后 addPeer）。
                if state in ("failed", "closed") or has_remote:
                    saved_callbacks = existing.snapshot_callbacks()
                    self.close(sid, device_id)
            sess = self.get_or_create(sid, device_id)
            sess.restore_callbacks(saved_callbacks)
            return self.runner().run_sync(
                sess.handle_offer(sdp, readonly=readonly), timeout=30.0
            )
        finally:
            with self._lock:
                self._offer_busy.discard(key)

    def handle_ice(self, sid: str, device_id: str, candidate: Dict[str, Any]) -> None:
        sess = self.get(sid, device_id)
        if sess is None:
            return
        self.runner().submit(sess.add_ice(candidate))

    def sync_control_transfer(
        self, session_id: str, device_id: str, controller_participant_id: str
    ) -> None:
        """控制权转移时关闭原控制者的 P2P DataChannel，并拆掉新控制者的只读连接以触发重协商。"""
        prefix = f"{session_id}:"
        target_sid = f"{prefix}{controller_participant_id}" if controller_participant_id else ""
        to_close: list[str] = []
        with self._lock:
            for (sid, did), sess in list(self._sessions.items()):
                if did != device_id:
                    continue
                if sid != session_id and not sid.startswith(prefix):
                    continue
                if target_sid and sid == target_sid:
                    if sess.input_channel is None and sess.adb_channel is None:
                        to_close.append(sid)
                else:
                    if sess.input_channel is not None or sess.adb_channel is not None:
                        to_close.append(sid)
        for sid in to_close:
            self.close(sid, device_id)

    def attach_video(self, sid: str, device_id: str, scrcpy_client: Any) -> None:
        sess = self.get(sid, device_id)
        if sess is None:
            return
        others_live = False
        with self._lock:
            for key, other in self._sessions.items():
                if key == (sid, device_id):
                    continue
                if other.device_id == device_id and other.has_scrcpy_source():
                    others_live = True
                    break
        sess.attach_video_source(scrcpy_client, request_keyframe=not others_live)

    def detach_video(self, sid: str, device_id: str) -> None:
        sess = self.get(sid, device_id)
        if sess is None:
            return
        sess.detach_video_source()

    def set_adaptive(self, device_id: str, enabled: bool, *, initial_bps: int = 8_000_000,
                     on_target_bps: Optional[Callable[[int], None]] = None) -> int:
        """Toggle TWCC-driven adaptive bitrate on every PC bound to ``device_id``."""
        with self._lock:
            keys = [k for k, s in self._sessions.items() if s.device_id == device_id]
        count = 0
        for key in keys:
            sess = self._sessions.get(key)
            if sess is None:
                continue
            if enabled and on_target_bps is not None:
                coro = sess.enable_adaptive_bitrate(initial_bps, on_target_bps)
            else:
                coro = sess.disable_adaptive_bitrate()
            if self._in_runner_loop():
                task = asyncio.get_running_loop().create_task(coro)
                task.add_done_callback(self._consume_task_error)
            else:
                self.runner().run_sync(coro)
            count += 1
        return count

    def reattach_for_device(self, device_id: str, new_client: Any) -> int:
        """Detach all sessions bound to ``device_id`` and re-attach to ``new_client``."""
        count = 0
        with self._lock:
            keys = [k for k, s in self._sessions.items() if s.device_id == device_id]
        for key in keys:
            sess = self._sessions.get(key)
            if sess is None:
                continue
            sess.detach_video_source()
            sess.attach_video_source(new_client)
            count += 1
        return count

    def close(self, sid: str, device_id: Optional[str] = None) -> None:
        """Close one session (when ``device_id`` is given) or every session
        for this tab (when omitted — used on socket disconnect)."""
        if device_id is None:
            # Close-all-for-sid path (browser disconnect, explicit "close tab").
            with self._lock:
                keys = [k for k in self._sessions if k[0] == sid]
                sessions = [self._sessions.pop(k) for k in keys]
            for sess in sessions:
                self._teardown(sess)
            return
        key = (sid, device_id)
        with self._lock:
            sess = self._sessions.pop(key, None)
        if sess is None:
            return
        self._teardown(sess)

    def _teardown(self, sess: PeerSession) -> None:
        sess.detach_video_source()
        coro = sess.close()
        try:
            if self._in_runner_loop():
                try:
                    running = asyncio.get_running_loop()
                except RuntimeError:
                    running = None
                if running is not None and running.is_running():
                    task = running.create_task(coro)
                    task.add_done_callback(self._consume_task_error)
                    return
                self.runner().submit(coro)
                return
            self.runner().run_sync(coro, timeout=5)
        except (RuntimeError, TimeoutError, asyncio.CancelledError) as exc:
            try:
                coro.close()
            except RuntimeError:
                pass
            _log.warning("[%s/%s] close error: %s", sess.sid, sess.device_id, exc)

    def close_all(self) -> None:
        with self._lock:
            sids = sorted({k[0] for k in self._sessions})
        for sid in sids:
            self.close(sid)

    def close_device(self, device_id: str) -> int:
        """Tear down every PeerSession bound to ``device_id`` regardless of sid.

        Used by the reservation layer to forcibly disconnect every browser
        watching a device when its reservation is released/expired.
        """
        with self._lock:
            keys = [k for k, s in self._sessions.items() if s.device_id == device_id]
            sessions = [self._sessions.pop(k) for k in keys]
        for sess in sessions:
            self._teardown(sess)
        return len(sessions)


_singleton: Optional[PeerManager] = None
_singleton_lock = threading.Lock()


def get_peer_manager() -> PeerManager:
    global _singleton
    with _singleton_lock:
        if _singleton is None:
            _singleton = PeerManager()
        return _singleton
