"""Platform Runner 远控用的 iOS 27+ CoreDevice HEVC 画面（主机不转码）。

只供本仓 ``runner.remote.ios``。设备通过 ``startmediastream`` 推 RTP/HEVC，
支持挂载在共享 :class:`CoreDeviceSession` 的单一 ``UserspaceRsdTunnel`` 上运行
（同时联动 ``session.set_media_stream_active(True/False)`` 解锁 ``UniversalHID`` 触控），
也兼容无共享会话时独立建隧道的模式。
iOS 27.0 以下会返回 code 9021，会话自动回退留在 WDA MJPEG。

对齐 WebAppFlaskauto-iOS ``ios/screen_transport/hevc_rsd.py`` 的稳定性增强：
- :class:`SsrcPicker`：锁定主视频 RTP SSRC，过滤 iOS/iPadOS 27 周期性冒出的孤立随机 SSRC 杂包；
- :func:`extend_seq`：RFC 3550 32 位扩展序列号用于 RTCP RR，避免 65535 回绕后编码器停摆；
- 静态画面 RTP 静默先发 PLI 关键帧探测，分包卡顿（有包无帧达 3s）自动重置解包器并请求 IDR。

本文件不属于双仓同构执行核，不放进 ``ap/``，也不引用 AutoPilot IDE。
环境变量 ``IOS_HEVC=0`` 关闭这条路径（测相机等需要独占媒体会话的场景）。
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import logging
import os
import struct
import threading
import time
import uuid
from collections.abc import Awaitable, Callable
from contextlib import suppress
from dataclasses import dataclass
from queue import Empty, Full, Queue
from typing import Any, Optional, cast

_log = logging.getLogger(__name__)

_HEVC_MIN = (27, 0, 0)
_READY_TIMEOUT = 25.0
_QUEUE_MAX = 45
_RTP_SILENCE_TIMEOUT = 10.0
_STALL_TIMEOUT = 3.0
_PLI_RETRY_INTERVAL = 0.2
_RECV_POLL_TIMEOUT = 0.25
_SWITCH_AFTER = 30
_INITIAL_SSRC_NEED = 2
_MAX_HELD_SSRCS = 8


def extend_seq(highest: int, seq: int) -> int:
    """RFC 3550 扩展 32 位最高序列号（处理 16 位 RTP seq 回绕与跨周期乱序晚到包）。"""
    seq16 = seq & 0xFFFF
    if highest == 0:
        return seq16
    cycles = (highest >> 16) & 0xFFFF
    last = highest & 0xFFFF
    if seq16 < last and (last - seq16) > 0x8000:
        cycles = (cycles + 1) & 0xFFFF
    elif seq16 > last and (seq16 - last) > 0x8000:
        if cycles == 0:
            return highest
        cycles -= 1
    ext = (cycles << 16) | seq16
    if ext > highest and ((ext - highest) & 0xFFFFFFFF) < 0x80000000:
        return ext
    return highest


class SsrcPicker:
    """锁定主视频 RTP SSRC 并忽略 iOS/iPadOS 27 偶发的孤立随机 SSRC 报文。"""

    def __init__(
        self,
        initial_need: int = _INITIAL_SSRC_NEED,
        switch_after: int = _SWITCH_AFTER,
    ) -> None:
        self.main: int | None = None
        self._initial_need = initial_need
        self._switch_after = switch_after
        self._held: dict[int, list[tuple[int, bytes, bool]]] = {}

    def push(
        self, ssrc: int, packet: tuple[int, bytes, bool]
    ) -> tuple[bool, list[tuple[int, bytes, bool]]] | None:
        if self.main == ssrc:
            return False, [packet]
        need = self._switch_after if self.main is not None else self._initial_need
        bucket = self._held.setdefault(ssrc, [])
        bucket.append(packet)
        if len(bucket) >= need:
            accepted = self._held.pop(ssrc)
            self._held.clear()
            self.main = ssrc
            return True, accepted
        if len(self._held) > _MAX_HELD_SSRCS:
            self._held = {k: v for k, v in self._held.items() if len(v) > 1}
        return None


class _BitReader:
    def __init__(self, data: bytes) -> None:
        self._data = data
        self._bit_pos = 0
        self._total_bits = len(data) * 8

    def read_bit(self) -> int:
        if self._bit_pos >= self._total_bits:
            raise ValueError("unexpected end of RBSP")
        byte_idx = self._bit_pos >> 3
        bit_offset = 7 - (self._bit_pos & 7)
        self._bit_pos += 1
        return (self._data[byte_idx] >> bit_offset) & 1

    def read_bits(self, count: int) -> int:
        val = 0
        for _ in range(count):
            val = (val << 1) | self.read_bit()
        return val

    def read_ue(self) -> int:
        leading_zeros = 0
        while self.read_bit() == 0:
            leading_zeros += 1
            if leading_zeros > 31:
                raise ValueError("invalid Exp-Golomb code")
        if leading_zeros == 0:
            return 0
        return (1 << leading_zeros) - 1 + self.read_bits(leading_zeros)


def _unescape_rbsp(data: bytes) -> bytes:
    out = bytearray()
    zeros = 0
    for byte in data:
        if zeros == 2 and byte == 3:
            zeros = 0
            continue
        out.append(byte)
        zeros = zeros + 1 if byte == 0 else 0
    return bytes(out)


def parse_hevc_sps_dimensions(sps_nal: bytes) -> tuple[int, int]:
    """从 H.265 SPS NAL 单元解析画面宽高（考虑 conformance_window_flag 裁剪）。"""
    raw = bytes(sps_nal or b"")
    if raw.startswith(b"\x00\x00\x00\x01"):
        raw = raw[4:]
    elif raw.startswith(b"\x00\x00\x01"):
        raw = raw[3:]
    if len(raw) < 16 or ((raw[0] >> 1) & 0x3F) != 33:
        return 0, 0
    rbsp = _unescape_rbsp(raw[2:])
    br = _BitReader(rbsp)
    try:
        _vps_id = br.read_bits(4)
        max_sub_layers_minus1 = br.read_bits(3)
        if max_sub_layers_minus1 > 6:
            return 0, 0
        _temporal_id_nesting_flag = br.read_bit()
        br.read_bits(96)
        sub_profile_present = [False] * max_sub_layers_minus1
        sub_level_present = [False] * max_sub_layers_minus1
        for idx in range(max_sub_layers_minus1):
            sub_profile_present[idx] = bool(br.read_bit())
            sub_level_present[idx] = bool(br.read_bit())
        if max_sub_layers_minus1 > 0:
            for _ in range(max_sub_layers_minus1, 8):
                br.read_bits(2)
        for idx in range(max_sub_layers_minus1):
            if sub_profile_present[idx]:
                br.read_bits(88)
            if sub_level_present[idx]:
                br.read_bits(8)
        _sps_id = br.read_ue()
        chroma_format_idc = br.read_ue()
        separate_colour_plane_flag = br.read_bit() if chroma_format_idc == 3 else 0
        pic_width = br.read_ue()
        pic_height = br.read_ue()
        conformance_window_flag = br.read_bit()
        if conformance_window_flag:
            left = br.read_ue()
            right = br.read_ue()
            top = br.read_ue()
            bottom = br.read_ue()
            if chroma_format_idc == 1 and not separate_colour_plane_flag:
                sub_w, sub_h = 2, 2
            elif chroma_format_idc == 2 and not separate_colour_plane_flag:
                sub_w, sub_h = 2, 1
            else:
                sub_w, sub_h = 1, 1
            pic_width -= sub_w * (left + right)
            pic_height -= sub_h * (top + bottom)
        if pic_width <= 0 or pic_height <= 0:
            return 0, 0
        return int(pic_width), int(pic_height)
    except ValueError:
        return 0, 0


def parse_ios_version(text: str) -> tuple[int, int, int]:
    parts: list[int] = []
    for raw in (text or "").split("."):
        digits = ""
        for ch in raw:
            if ch.isdigit():
                digits += ch
            else:
                break
        if not digits:
            break
        parts.append(int(digits))
    while len(parts) < 3:
        parts.append(0)
    return parts[0], parts[1], parts[2]


def hevc_supported_ios(version: str) -> bool:
    return parse_ios_version(version) >= _HEVC_MIN


def hevc_enabled_by_env() -> bool:
    raw = os.getenv("IOS_HEVC", "auto").strip().lower()
    return raw not in ("0", "false", "no", "off", "mjpeg")


def hevc_api_available() -> bool:
    """当前解释器的 pymobiledevice3 是否带 CoreDevice 屏幕流（需要 >= 11.17.0）。"""
    try:
        from pymobiledevice3.remote.core_device.screen_stream import (  # noqa: F401
            depacketize_hevc,
            hevc_codec_string_from_sps,
            hevc_decoder_configuration_record,
            open_media_receiver,
        )
        from pymobiledevice3.remote.userspace_tunnel import (  # noqa: F401
            UserspaceRsdTunnel,
        )
    except ImportError:
        return False
    return True


def frame_access_unit(nals: list[bytes], *, key: bool, reset: bool = False) -> bytes:
    """WebCodecs 访问单元：``[uint32 BE length][uint8 type][4 字节长度前缀 NAL]``。

    type 0 = key，1 = delta，2 = 必须重置解码器的 key。
    """
    au = b"".join(len(nal).to_bytes(4, "big") + nal for nal in nals)
    if key and reset:
        type_byte = 2
    elif key:
        type_byte = 0
    else:
        type_byte = 1
    return (len(au) + 1).to_bytes(4, "big") + bytes((type_byte,)) + au


def annexb_access_unit(unit: "HevcAccessUnit") -> bytes:
    """PyAV 用的 Annex-B。关键帧补上已见过的 VPS/SPS/PPS。"""
    have = {(nal[0] >> 1) & 0x3F for nal in unit.nals if nal}
    prefix: list[bytes] = []
    if unit.vps and 32 not in have:
        prefix.append(unit.vps)
    if unit.sps and 33 not in have:
        prefix.append(unit.sps)
    if unit.pps and 34 not in have:
        prefix.append(unit.pps)
    return b"".join(b"\x00\x00\x00\x01" + nal for nal in prefix + list(unit.nals))


@dataclass
class HevcAccessUnit:
    keyframe: bool
    reset: bool
    nals: list[bytes]
    codec_string: Optional[str] = None
    description: Optional[bytes] = None
    vps: Optional[bytes] = None
    sps: Optional[bytes] = None
    pps: Optional[bytes] = None

    def webcodecs_packet(self) -> bytes:
        return frame_access_unit(self.nals, key=self.keyframe, reset=self.reset)


def build_rtcp_pli(local_ssrc: int, remote_ssrc: int) -> bytes:
    return struct.pack(
        "!BBHII", 0x81, 0xCE, 2, local_ssrc & 0xFFFFFFFF, remote_ssrc & 0xFFFFFFFF
    )


def build_rtcp_rr(local_ssrc: int, remote_ssrc: int, highest_seq: int) -> bytes:
    """RR + 空 SDES。不发 RR 时设备会停掉编码器。"""
    rr = struct.pack(
        "!BBHIIBBBBIIII",
        0x81,
        0xC9,
        7,
        local_ssrc & 0xFFFFFFFF,
        remote_ssrc & 0xFFFFFFFF,
        0,
        0,
        0,
        0,
        highest_seq & 0xFFFFFFFF,
        0,
        0,
        0,
    )
    sdes = struct.pack(
        "!BBHIBBBB",
        0x81,
        0xCA,
        2,
        local_ssrc & 0xFFFFFFFF,
        0x01,
        0x00,
        0x00,
        0x00,
    )
    return rr + sdes


def _schedule(loop: asyncio.AbstractEventLoop, callback: Callable[[], None]) -> None:
    schedule = cast(Callable[[Callable[[], None]], object], loop.call_soon_threadsafe)
    _ = schedule(callback)


async def await_until_stopped(work: Awaitable[Any], stopped: asyncio.Event) -> Any:
    """``stopped`` 先到时取消 ``work`` 并返回 None。``work`` 先结束则返回它的结果。"""
    task = asyncio.ensure_future(work)
    stop_task = asyncio.ensure_future(stopped.wait())
    _done, pending = await asyncio.wait(
        {task, stop_task},
        return_when=asyncio.FIRST_COMPLETED,
    )
    for item in pending:
        item.cancel()
    for item in pending:
        with suppress(asyncio.CancelledError):
            await item
    if task in pending:
        return None
    return task.result()


class IosHevcStream:
    """一条设备的 HEVC 读流。``start`` 等到首个带 hvcC 的关键帧，或 25 秒失败。"""

    def __init__(self, udid: str, *, session: Any = None) -> None:
        self.udid = udid
        self._shared_session = session
        self._queue: Queue[HevcAccessUnit] = Queue(maxsize=_QUEUE_MAX)
        self._stop = threading.Event()
        self._cancel = threading.Event()
        self._ready = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._shared_future: concurrent.futures.Future[Any] | None = None
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._async_stop: Optional[asyncio.Event] = None
        self._tunnel: object | None = None
        self._media_transport: object | None = None
        self._key_event: Optional[asyncio.Event] = None
        self._error: Optional[BaseException] = None
        self._healthy = False
        self._codec_string: Optional[str] = None
        self._description: Optional[bytes] = None
        self._vps: Optional[bytes] = None
        self._sps: Optional[bytes] = None
        self._pps: Optional[bytes] = None
        self._video_size: tuple[int, int] = (0, 0)
        self._silence_timeout: float = _RTP_SILENCE_TIMEOUT
        self._last_rtp_at: float = 0.0
        self._want_key = False
        self._highest_seq = 0
        self._main_ssrc: int | None = None

    @property
    def video_size(self) -> tuple[int, int]:
        return self._video_size

    def start(self) -> None:
        if self._cancel.is_set():
            raise RuntimeError("HEVC 已取消")
        if self._thread and self._thread.is_alive():
            return
        if self._shared_future is not None and not self._shared_future.done():
            return
        if not hevc_api_available():
            raise RuntimeError("pymobiledevice3 没有 CoreDevice HEVC API（需要 >= 11.17.0）")
        self._stop.clear()
        if self._cancel.is_set():
            self._stop.set()
            raise RuntimeError("HEVC 已取消")
        self._ready.clear()
        self._error = None
        self._healthy = False
        self._async_stop = None
        shared = self._shared_session
        if (
            shared is not None
            and getattr(shared, "alive", False)
            and getattr(shared, "loop", None) is not None
        ):
            self._shared_future = asyncio.run_coroutine_threadsafe(
                self._run_guarded(), shared.loop
            )
        else:
            self._thread = threading.Thread(
                target=self._thread_main, name=f"hevc-{self.udid[:8]}", daemon=True
            )
            self._thread.start()
        if not self._ready.wait(_READY_TIMEOUT):
            self.stop()
            raise RuntimeError("HEVC 在时限内没有关键帧")
        if self._cancel.is_set() or self._stop.is_set():
            self.stop()
            raise RuntimeError("HEVC 已取消")
        if self._error is not None:
            err = self._error
            self.stop()
            raise RuntimeError(f"HEVC 开流失败: {err}") from err

    def _release_blockers(self) -> None:
        """从 stop 线程关掉自有隧道套接字和媒体口，唤醒库里不看取消的阻塞读。

        注意：当复用共享 ``CoreDeviceSession`` 时，``self._tunnel`` 为 None，
        不会误关共享隧道，只关闭本次视频流自己的 ``_media_transport``。
        """
        tunnel = self._tunnel
        tun = getattr(tunnel, "tun", None) if tunnel is not None else None
        for sock in (
            getattr(tun, "_peer", None),
            getattr(tun, "_pend", None),
        ):
            if sock is None:
                continue
            closer = getattr(sock, "close", None)
            if not callable(closer):
                continue
            try:
                closer()
            except Exception:
                pass
        transport = self._media_transport
        if transport is None:
            return
        closer = getattr(transport, "close", None)
        if not callable(closer):
            return
        loop = self._loop
        if self._shared_session is not None and loop is not None and loop.is_running():
            def _close_on_loop() -> None:
                with suppress(Exception):
                    closer()

            try:
                _schedule(loop, _close_on_loop)
            except RuntimeError:
                pass
            return
        try:
            closer()
        except Exception:
            pass

    def stop(self) -> None:
        self._cancel.set()
        self._stop.set()
        self._healthy = False
        self._release_blockers()
        loop = self._loop
        if loop is not None and loop.is_running():
            def _poke() -> None:
                ev = self._async_stop
                if ev is not None and not ev.is_set():
                    ev.set()

            try:
                _schedule(loop, _poke)
            except RuntimeError:
                pass
        fut = self._shared_future
        if fut is not None:
            with suppress(Exception):
                fut.result(timeout=5.0)
            if fut.done():
                self._shared_future = None
        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=5)
        if thread is None or not thread.is_alive():
            self._thread = None

    def thread_alive(self) -> bool:
        thread = self._thread
        if thread is not None and thread.is_alive():
            return True
        fut = self._shared_future
        return fut is not None and not fut.done()

    def read(self, timeout: float = 0.5) -> Optional[HevcAccessUnit]:
        if self._stop.is_set() and self._queue.empty():
            return None
        try:
            return self._queue.get(timeout=timeout)
        except Empty:
            return None

    def health(self) -> bool:
        alive = self.thread_alive()
        if not (self._healthy and alive and not self._stop.is_set()):
            return False
        last_rtp = self._last_rtp_at
        if last_rtp and (time.monotonic() - last_rtp) >= (self._silence_timeout * 1.8):
            self._healthy = False
            return False
        return True

    def request_keyframe(self) -> None:
        self._want_key = True
        loop = self._loop
        ev = self._key_event
        if loop is None or ev is None or not loop.is_running():
            return

        def _ask() -> None:
            ev.set()

        try:
            _schedule(loop, _ask)
        except RuntimeError:
            pass

    def _fail(self, exc: BaseException) -> None:
        self._error = exc
        self._healthy = False
        self._ready.set()

    async def _run_guarded(self) -> None:
        try:
            await self._run()
        except Exception as exc:  # noqa: BLE001
            self._fail(exc)
        finally:
            self._healthy = False
            self._ready.set()

    def _thread_main(self) -> None:
        try:
            asyncio.run(self._run())
        except Exception as exc:  # noqa: BLE001
            self._fail(exc)
        finally:
            self._healthy = False
            self._ready.set()

    async def _watch_stop(self) -> None:
        while not self._stop.is_set():
            await asyncio.sleep(0.05)
        ev = self._async_stop
        if ev is not None and not ev.is_set():
            ev.set()

    async def _run(self) -> None:
        from pymobiledevice3.remote.core_device.display_service import DisplayService
        from pymobiledevice3.remote.core_device.screen_stream import open_media_receiver
        from pymobiledevice3.remote.userspace_tunnel import UserspaceRsdTunnel

        self._loop = asyncio.get_running_loop()
        self._key_event = asyncio.Event()
        self._async_stop = asyncio.Event()
        if self._stop.is_set():
            self._async_stop.set()
        watcher = asyncio.create_task(self._watch_stop())
        shared = self._shared_session
        if shared is not None and getattr(shared, "alive", False):
            try:
                if self._stop.is_set():
                    return
                await await_until_stopped(
                    self._stream(shared.rsd, DisplayService, open_media_receiver),
                    self._async_stop,
                )
            finally:
                watcher.cancel()
                with suppress(asyncio.CancelledError):
                    await watcher
            return

        tunnel = None
        try:
            if self._stop.is_set():
                return
            tunnel = UserspaceRsdTunnel(serial=self.udid, remotepairing_fallback=False)
            self._tunnel = tunnel
            rsd = await await_until_stopped(tunnel.aopen(), self._async_stop)
            if rsd is None or self._stop.is_set():
                return
            await await_until_stopped(
                self._stream(rsd, DisplayService, open_media_receiver),
                self._async_stop,
            )
        finally:
            watcher.cancel()
            with suppress(asyncio.CancelledError):
                await watcher
            if tunnel is not None:
                with suppress(Exception):
                    await tunnel.aclose()

    async def _stream(self, rsd: Any, display_cls: Any, open_media_receiver: Any) -> None:
        sender_ip = rsd.service.address[0]
        client_session_id = uuid.uuid4()
        shared = self._shared_session
        async with display_cls(rsd) as service:
            transport, receiver_ip = open_media_receiver(
                service, (8 * 1024 * 1024, 4 * 1024 * 1024)
            )
            self._media_transport = transport
            try:
                try:
                    answer = await service.start_video_stream(
                        receiver_ip=receiver_ip,
                        receiver_port=transport.port,
                        sender_ip=sender_ip,
                        display_id=1,
                        client_session_id=client_session_id,
                    )
                except TypeError:
                    answer = await service.start_video_stream(
                        receiver_ip=receiver_ip,
                        receiver_port=transport.port,
                        sender_ip=sender_ip,
                        display_id=1,
                    )
                cfg = (answer.get("connection") or {}).get("streamConfig") or {}
                cfg_w = int(cfg.get("Width") or cfg.get("width") or 0)
                cfg_h = int(cfg.get("Height") or cfg.get("height") or 0)
                if cfg_w > 0 and cfg_h > 0 and self._video_size == (0, 0):
                    self._video_size = (cfg_w, cfg_h)
                source_port = int(cfg.get("SourcePort") or 0)
                local_ssrc = int(cfg.get("RemoteSSRC") or 0)
                remote_ssrc = int(cfg.get("LocalSSRC") or 0)
                rtcp_dest = (sender_ip, source_port) if source_port else None
                self._last_rtp_at = time.monotonic()
                self._healthy = True
                if shared is not None and hasattr(shared, "set_media_stream_active"):
                    shared.set_media_stream_active(True)
                rtcp_task = None
                if rtcp_dest and local_ssrc and remote_ssrc:
                    rtcp_task = asyncio.create_task(
                        self._rtcp_loop(transport, rtcp_dest, local_ssrc, remote_ssrc)
                    )
                try:
                    await self._recv_loop(transport, rtcp_dest, local_ssrc, remote_ssrc)
                finally:
                    if rtcp_task is not None:
                        rtcp_task.cancel()
                        with suppress(asyncio.CancelledError):
                            await rtcp_task
            finally:
                if shared is not None and hasattr(shared, "set_media_stream_active"):
                    shared.set_media_stream_active(False)
                with suppress(Exception):
                    await display_cls.stop_all_streams(rsd)
                with suppress(Exception):
                    transport.close()

    async def _rtcp_loop(
        self,
        transport: Any,
        dest: tuple[str, int],
        local_ssrc: int,
        remote_ssrc: int,
    ) -> None:
        while not self._stop.is_set():
            await asyncio.sleep(1.0)
            if self._stop.is_set():
                return
            seq = self._highest_seq
            if not seq:
                continue
            target_ssrc = self._main_ssrc or remote_ssrc
            with suppress(Exception):
                await transport.sendto(
                    build_rtcp_rr(local_ssrc, target_ssrc, seq), *dest
                )

    async def _recv_loop(
        self,
        transport: Any,
        rtcp_dest: tuple[str, int] | None,
        local_ssrc: int,
        remote_ssrc: int,
    ) -> None:
        from pymobiledevice3.remote.core_device.screen_stream import (
            depacketize_hevc,
            hevc_codec_string_from_sps,
            hevc_decoder_configuration_record,
        )

        fu = bytearray()
        current: list[bytes] = []
        au_key = False
        au_corrupt = False
        au_started_at: Optional[float] = None
        reset_next_key = False
        last_seq: Optional[int] = None
        picker = SsrcPicker()
        self._highest_seq = 0
        self._main_ssrc = None
        now = time.monotonic()
        if not self._last_rtp_at:
            self._last_rtp_at = now
        last_pli_at = 0.0
        silence_probed = False

        while not self._stop.is_set():
            if self._key_event is not None and self._key_event.is_set():
                self._key_event.clear()
                self._want_key = True
                reset_next_key = True

            now = time.monotonic()
            if self._want_key and (now - last_pli_at) >= _PLI_RETRY_INTERVAL:
                last_pli_at = now
                target_ssrc = self._main_ssrc or remote_ssrc
                await self._send_pli(transport, rtcp_dest, local_ssrc, target_ssrc)

            try:
                data = await asyncio.wait_for(
                    transport.recv(), timeout=_RECV_POLL_TIMEOUT
                )
            except asyncio.TimeoutError:
                silent_for = time.monotonic() - self._last_rtp_at
                if silent_for >= self._silence_timeout and not silence_probed:
                    # 静态屏幕 iOS 可能暂停发 RTP 包；先发一次 PLI 唤醒编码器再判定断流。
                    silence_probed = True
                    self._want_key = True
                    target_ssrc = self._main_ssrc or remote_ssrc
                    await self._send_pli(transport, rtcp_dest, local_ssrc, target_ssrc)
                elif silent_for >= (self._silence_timeout * 1.8):
                    self._healthy = False
                    return
                continue
            except Exception as exc:  # noqa: BLE001
                self._fail(exc)
                return

            if len(data) < 12:
                continue
            pt = data[1] & 0x7F
            if 64 <= pt <= 95:
                continue
            now = time.monotonic()
            self._last_rtp_at = now
            silence_probed = False
            marker = bool((data[1] >> 7) & 1)
            cc = data[0] & 0x0F
            header_len = 12 + cc * 4
            if data[0] & 0x10 and header_len + 4 <= len(data):
                ext_len = int.from_bytes(data[header_len + 2 : header_len + 4], "big")
                header_len += 4 + ext_len * 4
            if header_len > len(data):
                continue

            seq = int.from_bytes(data[2:4], "big")
            ssrc = int.from_bytes(data[8:12], "big")
            payload = data[header_len:]
            picked = picker.push(ssrc, (seq, payload, marker))
            if picked is None:
                continue
            fresh, batch = picked
            if fresh:
                _log.info("hevc %s locked onto RTP SSRC %08x", self.udid[:8], ssrc)
                self._main_ssrc = ssrc
                self._highest_seq = 0
                fu.clear()
                current = []
                au_key = False
                au_corrupt = False
                au_started_at = None
                last_seq = None

            for pkt_seq, pkt_payload, pkt_marker in batch:
                self._highest_seq = extend_seq(self._highest_seq, pkt_seq)
                if last_seq is not None and pkt_seq != ((last_seq + 1) & 0xFFFF):
                    forward = ((pkt_seq - last_seq) & 0xFFFF) < 0x8000
                    if forward:
                        fu.clear()
                        au_corrupt = True
                        reset_next_key = True
                        self._want_key = True
                        if (now - last_pli_at) >= _PLI_RETRY_INTERVAL:
                            last_pli_at = now
                            target_ssrc = self._main_ssrc or remote_ssrc
                            await self._send_pli(
                                transport, rtcp_dest, local_ssrc, target_ssrc
                            )
                if last_seq is None or ((pkt_seq - last_seq) & 0xFFFF) < 0x8000:
                    last_seq = pkt_seq
                nals: list[bytes] = []
                depacketize_hevc(pkt_payload, fu, nals)
                for nal in nals:
                    if not nal:
                        continue
                    nt = (nal[0] >> 1) & 0x3F
                    if nt == 32:
                        if nal != self._vps:
                            if self._vps is not None:
                                reset_next_key = True
                            self._vps = nal
                            self._description = None
                    elif nt == 33:
                        sps_changed = nal != self._sps
                        if sps_changed:
                            if self._sps is not None:
                                reset_next_key = True
                            self._sps = nal
                            self._description = None
                        sps_w, sps_h = parse_hevc_sps_dimensions(nal)
                        if sps_w > 0 and sps_h > 0:
                            self._video_size = (sps_w, sps_h)
                        if sps_changed or self._codec_string is None:
                            with suppress(Exception):
                                self._codec_string = hevc_codec_string_from_sps(nal)
                    elif nt == 34:
                        if nal != self._pps:
                            if self._pps is not None:
                                reset_next_key = True
                            self._pps = nal
                            self._description = None
                    if nt in (19, 20, 21):
                        au_key = True
                    current.append(nal)
                if not pkt_marker:
                    if au_started_at is None and (current or fu):
                        au_started_at = now
                    continue
                au_started_at = None
                if au_corrupt or not current:
                    current = []
                    au_key = False
                    au_corrupt = False
                    continue
                if (
                    self._vps
                    and self._sps
                    and self._pps
                    and self._description is None
                    and self._codec_string
                ):
                    with suppress(Exception):
                        self._description = hevc_decoder_configuration_record(
                            self._vps, self._sps, self._pps
                        )
                reset = bool(au_key and reset_next_key)
                if au_key:
                    self._want_key = False
                    if reset:
                        reset_next_key = False
                unit = HevcAccessUnit(
                    keyframe=au_key,
                    reset=reset,
                    nals=current,
                    codec_string=self._codec_string,
                    description=self._description,
                    vps=self._vps,
                    sps=self._sps,
                    pps=self._pps,
                )
                current = []
                au_key = False
                self._enqueue(unit)
                if unit.keyframe and unit.description and unit.codec_string:
                    self._ready.set()

            if (
                au_started_at is not None
                and (current or fu)
                and (now - au_started_at) >= _STALL_TIMEOUT
            ):
                _log.warning(
                    "hevc %s incomplete frame stalled for %.1fs; resetting depacketizer",
                    self.udid[:8],
                    now - au_started_at,
                )
                au_started_at = None
                fu.clear()
                current = []
                au_key = False
                au_corrupt = True
                reset_next_key = True
                self._want_key = True

    def _arm_resync(self) -> None:
        self._want_key = True
        if self._key_event is not None:
            self._key_event.set()

    def _enqueue(self, unit: HevcAccessUnit) -> None:
        if self._queue.full():
            if not unit.keyframe:
                self._arm_resync()
                return
            with suppress(Empty):
                self._queue.get_nowait()
            unit.reset = True
        try:
            self._queue.put_nowait(unit)
        except Full:
            self._arm_resync()

    @staticmethod
    async def _send_pli(
        transport: Any,
        dest: tuple[str, int] | None,
        local_ssrc: int,
        remote_ssrc: int,
    ) -> None:
        if not dest or not local_ssrc or not remote_ssrc:
            return
        with suppress(Exception):
            await transport.sendto(build_rtcp_pli(local_ssrc, remote_ssrc), *dest)
