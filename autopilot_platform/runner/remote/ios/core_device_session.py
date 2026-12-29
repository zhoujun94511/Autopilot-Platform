"""iOS 27+ 远控单设备共享 CoreDevice Userspace RSD 会话。

对齐 WebAppFlaskauto-iOS ``ios/core_device_session.py`` 与 ``ios/ios_adapter.py``：
每台设备在独立后台事件循环线程内仅维护一条 ``UserspaceRsdTunnel``，供
``DisplayService``（HEVC 视频流）、``UniversalHID``（触控/键盘/双指缩放）、
``IndigoHID``（实体按键/背光调暗）、``Pasteboard``、``ScreenCapture``、
``AppService``、``SpringBoardServices``（实时横竖屏监听）及 ``NotificationProxy``
（锁屏事件监听）共享复用，消除双隧道竞争与 WDA 签名启动开销。

当 iOS < 27、未开启开发者模式、处于通话（9022）或环境禁用 CoreDevice 时，
抛出带明确分类码的 :class:`CoreDeviceError`，由 :class:`IosRemoteSession`
无缝回退至原有 ``IosDevicePrep`` + ``WdaClient`` + ``MjpegReader`` 兜底链路。
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import logging
import os
import threading
from collections.abc import Coroutine
from contextlib import suppress
from typing import Any, Callable, TypeVar

_log = logging.getLogger(__name__)
_T = TypeVar("_T")

LOCK_NOTIFICATION = "com.apple.springboard.lockcomplete"

DEVELOPER_MODE_OFF_MESSAGE = (
    "设备未开启「开发者模式」（已自动在手机设置中呼出该选项）。"
    "请在 iPhone 打开：设置 → 隐私与安全性 → 开发者模式 → 开启并重启后重试。"
)


class CoreDeviceErrorCode:
    """稳定机器可读的 iOS CoreDevice 错误分类码。"""

    DEVICE_IN_CALL = "DEVICE_IN_CALL"
    IOS_VERSION_UNSUPPORTED = "IOS_VERSION_UNSUPPORTED"
    DEVELOPER_MODE_DISABLED = "DEVELOPER_MODE_DISABLED"
    DEVICE_NOT_TRUSTED = "DEVICE_NOT_TRUSTED"
    DEVICE_LOCKED = "DEVICE_LOCKED"
    DDI_MOUNT_FAILED = "DDI_MOUNT_FAILED"
    DEVICE_DISCONNECTED = "DEVICE_DISCONNECTED"
    IOS17_TUNNEL_FAILED = "IOS17_TUNNEL_FAILED"
    SCREEN_PROVIDER_FAILED = "SCREEN_PROVIDER_FAILED"
    SCREENSHOT_FAILED = "SCREENSHOT_FAILED"
    FEATURE_DISABLED = "FEATURE_DISABLED"
    BAD_REQUEST = "BAD_REQUEST"
    COREDEVICE_ERROR = "COREDEVICE_ERROR"


class CoreDeviceError(RuntimeError):
    """携带稳定 ``code`` 与简明可操作提示的 CoreDevice 异常。"""

    def __init__(
        self,
        code: str,
        message: str = "",
        detail: dict[str, Any] | None = None,
    ) -> None:
        msg = message or code
        super().__init__(msg)
        self.code = code
        self.message = msg
        self.detail: dict[str, Any] = dict(detail or {})


def truncate_error_text(text: str, limit: int = 240) -> str:
    cleaned = " ".join(str(text or "").split())
    if len(cleaned) > limit:
        return cleaned[:limit] + "..."
    return cleaned


def normalize_orientation(val: Any) -> str:
    """将 SpringBoard InterfaceOrientation 枚举或字符串归一化为 4 个标准方向。"""
    name = str(getattr(val, "name", val) or "").upper()
    if "UPSIDE" in name:
        return "PORTRAIT_UPSIDEDOWN"
    if "LANDSCAPE_RIGHT" in name or name.endswith("RIGHT"):
        return "LANDSCAPE_RIGHT"
    if "LANDSCAPE_LEFT" in name or name.endswith("LEFT") or "LANDSCAPE" in name:
        return "LANDSCAPE_LEFT"
    return "PORTRAIT"


def classify_ios_error(
    exc: BaseException,
    *,
    default_code: str = CoreDeviceErrorCode.COREDEVICE_ERROR,
    context: str = "",
) -> CoreDeviceError:
    """将 pymobiledevice3 / CoreDevice / lockdown 底层异常分类为可读业务错误。"""
    if isinstance(exc, CoreDeviceError):
        return exc

    with suppress(Exception):
        from pymobiledevice3.remote.core_device.display_service import (
            is_media_in_use_error,
        )

        if is_media_in_use_error(exc):
            return CoreDeviceError(
                CoreDeviceErrorCode.DEVICE_IN_CALL,
                "设备当前正在语音或视频通话中（CoreDevice 9022），请先挂断通话再重试",
                {"coredevice_code": 9022},
            )

    raw = str(exc) or type(exc).__name__
    low = raw.lower()
    short = truncate_error_text(raw)

    if "9022" in raw or "call is currently in progress" in low:
        return CoreDeviceError(
            CoreDeviceErrorCode.DEVICE_IN_CALL,
            "设备当前正在语音或视频通话中（CoreDevice 9022），请先挂断通话再重试",
            {"coredevice_code": 9022},
        )
    if "9021" in raw or "requires ios 27" in low:
        return CoreDeviceError(
            CoreDeviceErrorCode.IOS_VERSION_UNSUPPORTED,
            "当前设备系统版本不支持原生远程控制（CoreDevice 9021，需要 iOS 27.0+）",
            {"coredevice_code": 9021},
        )
    if (
        "developermodeisnotenabled" in low
        or "developer mode" in low
        or "开发者模式" in raw
    ):
        return CoreDeviceError(
            CoreDeviceErrorCode.DEVELOPER_MODE_DISABLED,
            "设备未开启「开发者模式」，请在 设置 → 隐私与安全性 → 开发者模式 中开启并重启后重试",
        )
    if (
        "invalidhostid" in low
        or "pairingdialogresponsepending" in low
        or "pair record" in low
        or "not paired" in low
        or "trust this computer" in low
    ):
        return CoreDeviceError(
            CoreDeviceErrorCode.DEVICE_NOT_TRUSTED,
            "设备尚未信任此电脑或配对记录已失效，请解锁设备并点击「信任」后重试",
        )
    if "passwordprotected" in low or "device is locked" in low or "passcode" in low:
        return CoreDeviceError(
            CoreDeviceErrorCode.DEVICE_LOCKED,
            "设备处于锁屏状态，请先解锁设备后重试",
        )
    if "developer disk image" in low or "image mounter" in low or "ddi" in low:
        return CoreDeviceError(
            CoreDeviceErrorCode.DDI_MOUNT_FAILED,
            f"开发者磁盘镜像（DDI）挂载失败：{short}",
        )
    if (
        "broken pipe" in low
        or "connection reset" in low
        or "muxerror" in low
        or "device not found" in low
        or "not connected" in low
        or "disconnected" in low
    ):
        return CoreDeviceError(
            CoreDeviceErrorCode.DEVICE_DISCONNECTED,
            "设备连接已断开，请检查数据线连接后重试",
        )
    if isinstance(exc, TimeoutError) or (
        isinstance(exc, OSError) and ("timed out" in low or "timeout" in low)
    ):
        msg = (
            f"{context}超时，请确认设备已亮屏解锁并检查连接后重试"
            if context
            else "设备响应超时，请确认设备已亮屏解锁并检查连接后重试"
        )
        return CoreDeviceError(default_code, msg)

    msg = f"{context}: {short}" if context else short
    return CoreDeviceError(default_code, msg)


def coredevice_hid_api_available() -> bool:
    """检查当前 Python 环境的 pymobiledevice3 是否同时具备 CoreDevice HID 与屏幕流 API。"""
    try:
        from pymobiledevice3.remote.core_device.hid_service import (  # noqa: F401
            IndigoHIDService,
            UniversalHIDServiceService,
        )
        from pymobiledevice3.remote.core_device.screen_stream import (  # noqa: F401
            open_media_receiver,
        )
        from pymobiledevice3.remote.userspace_tunnel import (  # noqa: F401
            UserspaceRsdTunnel,
        )
    except ImportError:
        return False
    return True


def resolve_ios_control_mode(
    ios_version: str,
    *,
    hevc_wanted: bool,
    hid_available: bool | None = None,
) -> str:
    """解析 iOS 远控控制模式：``coredevice``（免 WDA 原生 HID）或 ``wda``。

    环境变量 ``IOS_CONTROL_MODE``：
    - ``auto``（默认）：iOS 27+ 且 HEVC + CoreDevice HID API 可用时优先 ``coredevice``，
      失败自动回退 ``wda``。
    - ``coredevice``：强制优先尝试 CoreDevice HID（若启动失败且未设 ``IOS_COREDEVICE_STRICT=1``，
      仍允许回退 ``wda`` 兜底）。
    - ``wda``：跳过免 WDA CoreDevice 控制，直接走原有 ``IosDevicePrep`` + ``WdaClient``。
    """
    mode = os.getenv("IOS_CONTROL_MODE", "auto").strip().lower()
    if mode == "wda":
        return "wda"
    has_hid = coredevice_hid_api_available() if hid_available is None else bool(hid_available)
    if not has_hid or not hevc_wanted:
        return "wda"
    if mode == "coredevice":
        return "coredevice"
    from .hevc_stream import hevc_supported_ios

    if hevc_supported_ios(ios_version):
        return "coredevice"
    return "wda"


def check_and_reveal_developer_mode(udid: str) -> bool:
    """仅当设备明确报告未开启开发者模式时返回 False，并自动通过 AMFI 在设置中呼出开关。"""

    async def _probe() -> bool:
        from pymobiledevice3.lockdown import create_using_usbmux
        from pymobiledevice3.services.amfi import AmfiService

        lockdown: Any = await create_using_usbmux(serial=udid)
        try:
            enabled = await lockdown.get_developer_mode_status()
            if enabled:
                return True
            try:
                await AmfiService(lockdown).reveal_developer_mode_option_in_ui()
                _log.info("amfi: revealed Developer Mode option in UI for %s", udid[:8])
            except Exception as reveal_exc:  # noqa: BLE001
                _log.warning(
                    "amfi: reveal Developer Mode failed for %s: %s",
                    udid[:8],
                    reveal_exc,
                )
            return False
        finally:
            with suppress(Exception):
                await lockdown.close()

    coro = _probe()
    try:
        return asyncio.run(asyncio.wait_for(coro, timeout=8.0))
    except Exception as exc:  # noqa: BLE001
        coro.close()
        _log.debug("amfi: developer mode probe skipped for %s: %s", udid[:8], exc)
        return True


def ensure_ddi_mounted_for_coredevice(udid: str) -> tuple[bool, str]:
    """进程内快速检查/挂载 Developer Disk Image（已挂载时 <1s 返回，不启动 go-ios tunnel）。"""
    if not check_and_reveal_developer_mode(udid):
        return False, DEVELOPER_MODE_OFF_MESSAGE

    async def _check_or_mount() -> tuple[bool, str]:
        from pymobiledevice3.lockdown import create_using_usbmux
        from pymobiledevice3.services.mobile_image_mounter import (
            AlreadyMountedError,
            PersonalizedImageMounter,
            auto_mount,
        )

        lockdown: Any = await create_using_usbmux(serial=udid, autopair=False)
        result: tuple[bool, str] = (False, "")
        try:
            async with PersonalizedImageMounter(lockdown) as mounter:
                for img_type in ("Personalized", "Developer"):
                    try:
                        if await mounter.is_image_mounted(img_type):
                            result = (True, f"{img_type} DDI already mounted")
                            break
                    except Exception as probe_exc:  # noqa: BLE001
                        _log.debug(
                            "DDI %s probe skipped for %s: %s",
                            img_type,
                            udid[:8],
                            probe_exc,
                        )
            if not result[0]:
                try:
                    await asyncio.wait_for(auto_mount(lockdown), timeout=45.0)
                    result = (True, "pymobiledevice3 auto_mount ok")
                except AlreadyMountedError:
                    result = (True, "DDI already mounted")
        finally:
            with suppress(Exception):
                await lockdown.close()
        return result

    coro = _check_or_mount()
    try:
        return asyncio.run(asyncio.wait_for(coro, timeout=50.0))
    except Exception as exc:  # noqa: BLE001
        coro.close()
        return False, str(exc) or type(exc).__name__


class CoreDeviceSession:
    """单台设备共享的 UserspaceRsdTunnel + RSD 会话持有者（线程安全）。"""

    def __init__(
        self,
        udid: str,
        *,
        connect_timeout: float = 20.0,
        on_orientation: Callable[[str], None] | None = None,
        on_lock: Callable[[], None] | None = None,
    ) -> None:
        self.udid = udid
        self.connect_timeout = float(connect_timeout)
        self._on_orientation = on_orientation
        self._on_lock = on_lock
        self._lock = threading.RLock()
        self._thread: threading.Thread | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._ready = threading.Event()
        self._stop_event: asyncio.Event | None = None
        self._closing = threading.Event()
        self._error: BaseException | None = None
        self._tunnel: Any = None
        self._rsd: Any = None
        self._alive = False
        self._starting = False
        self._media_stream_active = False
        # 运行在 self._loop 上的长生命周期 HID 句柄缓存
        self._uni_hid: Any = None
        self._indigo_hid: Any = None
        self._keyboard_id: int | None = None
        self._hid_lock: asyncio.Lock | None = None

    @property
    def hid_lock(self) -> asyncio.Lock:
        if self._hid_lock is None:
            self._hid_lock = asyncio.Lock()
        return self._hid_lock

    @property
    def alive(self) -> bool:
        return bool(
            self._alive
            and not self._closing.is_set()
            and self._thread is not None
            and self._thread.is_alive()
            and self._loop is not None
            and self._loop.is_running()
            and self._rsd is not None
        )

    @property
    def rsd(self) -> Any:
        return self._rsd

    @property
    def loop(self) -> asyncio.AbstractEventLoop | None:
        return self._loop

    @property
    def media_stream_active(self) -> bool:
        return bool(self._media_stream_active and self.alive)

    def set_media_stream_active(self, active: bool) -> None:
        self._media_stream_active = bool(active)

    def start(self) -> None:
        is_initiator = False
        with self._lock:
            if self.alive:
                return
            if not self._starting:
                self._starting = True
                is_initiator = True
                self._closing.clear()
                self._ready.clear()
                self._error = None
                self._alive = False
                self._thread = threading.Thread(
                    target=self._thread_main,
                    name=f"coredevice-{self.udid[:8]}",
                    daemon=True,
                )
                self._thread.start()
        if not self._ready.wait(self.connect_timeout + 5.0):
            if is_initiator:
                self.close()
            raise CoreDeviceError(
                CoreDeviceErrorCode.IOS17_TUNNEL_FAILED,
                "CoreDevice 隧道建立超时，请解锁设备并确认已信任此电脑后重试",
            )
        with self._lock:
            err = self._error
            alive = self.alive
        if isinstance(err, BaseException):
            if is_initiator:
                self.close()
            raise classify_ios_error(
                err,
                default_code=CoreDeviceErrorCode.IOS17_TUNNEL_FAILED,
                context="CoreDevice 隧道连接失败",
            ) from err
        if not alive:
            raise CoreDeviceError(
                CoreDeviceErrorCode.IOS17_TUNNEL_FAILED,
                "CoreDevice 隧道未能保持就绪，请重试",
            )

    def _release_tunnel_blockers(self) -> None:
        tunnel = self._tunnel
        tun = getattr(tunnel, "tun", None) if tunnel is not None else None
        for sock in (getattr(tun, "_peer", None), getattr(tun, "_pend", None)):
            if sock is None:
                continue
            closer = getattr(sock, "close", None)
            if callable(closer):
                with suppress(Exception):
                    closer()

    def close(self) -> None:
        self._closing.set()
        with self._lock:
            loop = self._loop
            stop_ev = self._stop_event
            thread = self._thread
            self._alive = False
            self._starting = False
            self._media_stream_active = False
        self._release_tunnel_blockers()
        if loop is not None and loop.is_running() and stop_ev is not None:
            with suppress(Exception):
                loop.call_soon_threadsafe(stop_ev.set)
        self._ready.set()
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=5.0)
        with self._lock:
            if thread is None or not thread.is_alive():
                self._thread = None
                self._loop = None
                self._stop_event = None
                self._rsd = None
                self._tunnel = None
                self._uni_hid = None
                self._indigo_hid = None
                self._keyboard_id = None

    def run(self, coro: Coroutine[Any, Any, _T], timeout: float = 15.0) -> _T:
        """在共享会话的事件循环线程上同步执行协程并返回结果。"""
        try:
            if not self.alive:
                if self._closing.is_set():
                    raise CoreDeviceError(
                        CoreDeviceErrorCode.DEVICE_DISCONNECTED,
                        "CoreDevice 会话已关闭",
                    )
                self.start()
            loop = self._loop
            if loop is None or not loop.is_running():
                raise CoreDeviceError(
                    CoreDeviceErrorCode.DEVICE_DISCONNECTED,
                    "CoreDevice 会话未连接",
                )
            fut = asyncio.run_coroutine_threadsafe(coro, loop)
        except BaseException:
            coro.close()
            raise
        try:
            return fut.result(timeout=timeout)
        except concurrent.futures.TimeoutError as exc:
            fut.cancel()
            raise CoreDeviceError(
                CoreDeviceErrorCode.COREDEVICE_ERROR,
                "CoreDevice 操作超时，请检查设备连接状态",
            ) from exc
        except CoreDeviceError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise classify_ios_error(
                exc, default_code=CoreDeviceErrorCode.COREDEVICE_ERROR
            ) from exc

    async def get_universal_hid(self) -> Any:
        from pymobiledevice3.remote.core_device.hid_service import (
            UniversalHIDServiceService,
        )

        if self._uni_hid is None:
            svc = UniversalHIDServiceService(self._rsd)
            await svc.connect()
            self._uni_hid = svc
        return self._uni_hid

    async def get_keyboard_service_id(self) -> int:
        if self._keyboard_id is None:
            uni = await self.get_universal_hid()
            self._keyboard_id = int(await uni.create_keyboard_service())
        return self._keyboard_id

    async def get_indigo_hid(self) -> Any:
        from pymobiledevice3.remote.core_device.hid_service import IndigoHIDService

        if self._indigo_hid is None:
            svc = IndigoHIDService(self._rsd)
            await svc.connect()
            self._indigo_hid = svc
        return self._indigo_hid

    async def reset_hid(self) -> None:
        """传输异常后清理缓存的 HID 服务句柄，下次操作自动重连恢复。"""
        for attr in ("_uni_hid", "_indigo_hid"):
            svc = getattr(self, attr, None)
            setattr(self, attr, None)
            if svc is not None:
                with suppress(Exception):
                    await svc.close()
        self._keyboard_id = None

    def _thread_main(self) -> None:
        try:
            asyncio.run(self._lifecycle())
        except Exception as exc:  # noqa: BLE001
            _log.warning("coredevice session %s ended: %s", self.udid[:8], exc)
            self._error = exc
        finally:
            with self._lock:
                self._alive = False
                self._starting = False
            self._ready.set()

    async def _lifecycle(self) -> None:
        from pymobiledevice3.remote.userspace_tunnel import UserspaceRsdTunnel
        from .hevc_stream import await_until_stopped

        self._loop = asyncio.get_running_loop()
        stop_ev = asyncio.Event()
        self._stop_event = stop_ev
        if self._closing.is_set():
            stop_ev.set()
            self._ready.set()
            return
        self._hid_lock = asyncio.Lock()
        tunnel: Any = UserspaceRsdTunnel(
            serial=self.udid, remotepairing_fallback=False
        )
        self._tunnel = tunnel
        try:
            rsd = await await_until_stopped(
                asyncio.wait_for(tunnel.aopen(), timeout=self.connect_timeout),
                stop_ev,
            )
            if rsd is None or self._closing.is_set():
                with self._lock:
                    self._error = RuntimeError("CoreDevice 隧道已取消")
                    self._starting = False
                self._ready.set()
                with suppress(Exception):
                    await tunnel.aclose()
                return
        except Exception as exc:  # noqa: BLE001
            with self._lock:
                self._error = exc
                self._starting = False
            self._ready.set()
            with suppress(Exception):
                await tunnel.aclose()
            return

        with self._lock:
            self._rsd = rsd
            self._alive = True
            self._starting = False
        self._ready.set()
        _log.info("coredevice session ready for %s", self.udid[:8])
        watch_tasks: list[asyncio.Task[Any]] = []
        if self._on_orientation is not None:
            watch_tasks.append(asyncio.create_task(self._watch_orientation(rsd, stop_ev)))
        if self._on_lock is not None:
            watch_tasks.append(asyncio.create_task(self._watch_lock(rsd, stop_ev)))
        try:
            await stop_ev.wait()
        finally:
            for task in watch_tasks:
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await task
            await self.reset_hid()
            with suppress(Exception):
                from pymobiledevice3.remote.core_device.display_service import (
                    DisplayService,
                )

                await asyncio.wait_for(DisplayService.stop_all_streams(rsd), timeout=3.0)
            with suppress(Exception):
                await tunnel.aclose()
            self._rsd = None
            self._tunnel = None
            self._alive = False
            _log.info("coredevice session closed for %s", self.udid[:8])

    async def _watch_orientation(self, rsd: Any, stop_ev: asyncio.Event) -> None:
        from pymobiledevice3.services.springboard import SpringBoardServicesService

        try:
            poll_s = max(
                0.5, float(os.getenv("IOS_ORIENTATION_POLL_SECONDS", "2.5") or 2.5)
            )
        except ValueError:
            poll_s = 2.5
        last: str | None = None
        while not stop_ev.is_set():
            try:
                async with SpringBoardServicesService(rsd) as sb:
                    while not stop_ev.is_set():
                        val = await sb.get_interface_orientation()
                        orient = normalize_orientation(val)
                        if orient != last:
                            last = orient
                            if self._on_orientation is not None:
                                with suppress(Exception):
                                    self._on_orientation(orient)
                        await asyncio.sleep(poll_s)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                _log.debug("orientation watch %s: %s", self.udid[:8], exc)
                await asyncio.sleep(2.0)

    async def _watch_lock(self, rsd: Any, stop_ev: asyncio.Event) -> None:
        from pymobiledevice3.services.notification_proxy import (
            NotificationProxyService,
        )

        while not stop_ev.is_set():
            try:
                async with NotificationProxyService(rsd) as np:
                    await np.notify_register_dispatch(LOCK_NOTIFICATION)
                    gen: Any = np.receive_notification()
                    if hasattr(gen, "__anext__"):
                        try:
                            while not stop_ev.is_set():
                                try:
                                    msg = await asyncio.wait_for(
                                        gen.__anext__(), timeout=2.0
                                    )
                                except asyncio.TimeoutError:
                                    continue
                                except StopAsyncIteration:
                                    break
                                name = (
                                    msg.get("Name")
                                    if isinstance(msg, dict)
                                    else str(msg)
                                )
                                if name == LOCK_NOTIFICATION and self._on_lock is not None:
                                    with suppress(Exception):
                                        self._on_lock()
                        finally:
                            aclose: Any = getattr(gen, "aclose", None)
                            if aclose is not None:
                                with suppress(Exception):
                                    await aclose()
                    else:
                        while not stop_ev.is_set():
                            try:
                                msg = await asyncio.wait_for(gen, timeout=2.0)
                            except asyncio.TimeoutError:
                                continue
                            name = (
                                msg.get("Name")
                                if isinstance(msg, dict)
                                else str(msg)
                            )
                            if name == LOCK_NOTIFICATION and self._on_lock is not None:
                                with suppress(Exception):
                                    self._on_lock()
                            gen = np.receive_notification()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                _log.debug("lock watch %s: %s", self.udid[:8], exc)
                await asyncio.sleep(3.0)
