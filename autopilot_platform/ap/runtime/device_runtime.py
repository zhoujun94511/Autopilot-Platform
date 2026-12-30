"""进程内设备运行时：UDID 粘滞绑定独立端口族。

一台设备在本进程生命周期内固定占用同一套 Appium/UIA2/WDA 端口，
避免并行时按勾选顺序重排 slot 导致残留 WDA/UIA2 串台。
"""

from __future__ import annotations

import contextvars
import os
import threading
from dataclasses import dataclass

from .port_allocator import PortAllocator, PortSet, is_port_free


def _max_slots() -> int:
    try:
        return max(2, min(64, int(os.getenv("AUTOPILOT_MAX_DEVICE_SLOTS", "32"))))
    except (TypeError, ValueError):
        return 32


@dataclass(frozen=True)
class IsolatedRuntime:
    udid: str
    platform: str
    ports: PortSet

    @property
    def slot(self) -> int:
        return self.ports.slot

    @property
    def appium_url(self) -> str:
        return f"http://127.0.0.1:{self.ports.appium_port}"

    @property
    def uses_local_appium(self) -> bool:
        plat = (self.platform or "").strip().lower()
        return plat.startswith("android") or plat.startswith("ios")


def _is_reusable_appium(port: int, timeout: float = 0.3) -> bool:
    """检查默认端口（如 4723）上是否已有存活的 Appium 服务可供复用。"""
    import json
    import urllib.error
    import urllib.request

    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    for path in ("/status", "/wd/hub/status"):
        url = f"http://127.0.0.1:{int(port)}{path}"
        try:
            with opener.open(url, timeout=timeout) as resp:
                if getattr(resp, "status", 0) != 200:
                    continue
                body = json.loads(resp.read(4096).decode("utf-8", errors="ignore"))
                if isinstance(body, dict) and isinstance(body.get("value"), dict):
                    return True
        except (urllib.error.URLError, OSError, ValueError, TypeError):
            continue
    return False


class DeviceRuntimeRegistry:
    """UDID → 端口粘滞表 + 引用计数。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._by_udid: dict[str, IsolatedRuntime] = {}
        self._refs: dict[str, int] = {}
        self._slot_owner: dict[int, str] = {}

    def acquire(self, udid: str, platform: str) -> IsolatedRuntime:
        uid = (udid or "").strip()
        if not uid:
            raise RuntimeError("acquire_device_runtime 需要非空 UDID")
        plat = (platform or "").strip().lower() or "android"
        recycle_port: int | None = None
        with self._lock:
            existing = self._by_udid.get(uid)
            if existing is not None:
                self._refs[uid] = int(self._refs.get(uid) or 0) + 1
                if existing.platform != plat and plat in {"android", "ios"}:
                    return IsolatedRuntime(udid=uid, platform=plat, ports=existing.ports)
                return existing
            slot, recycle_port = self._alloc_slot_unlocked(uid, plat)
            ports = PortAllocator.ports_for_slot(slot)
            rt = IsolatedRuntime(udid=uid, platform=plat, ports=ports)
            self._by_udid[uid] = rt
            self._slot_owner[slot] = uid
            self._refs[uid] = 1
        if recycle_port is not None:
            _stop_recycled_appium(recycle_port)
        return rt

    def release(self, udid: str) -> None:
        uid = (udid or "").strip()
        if not uid:
            return
        with self._lock:
            n = int(self._refs.get(uid) or 0) - 1
            if n > 0:
                self._refs[uid] = n
                return
            self._refs.pop(uid, None)
            # 粘滞：引用归零仍保留端口映射，供下一 Job 热复用。
            # 仅当槽位耗尽时，acquire 会回收 ref=0 的最旧条目。

    def peek(self, udid: str) -> IsolatedRuntime | None:
        uid = (udid or "").strip()
        if not uid:
            return None
        with self._lock:
            return self._by_udid.get(uid)

    def reset(self) -> None:
        with self._lock:
            self._by_udid.clear()
            self._refs.clear()
            self._slot_owner.clear()

    def _alloc_slot_unlocked(
        self, uid: str, platform: str = "android"
    ) -> tuple[int, int | None]:
        max_slots = _max_slots()
        plat = (platform or "").strip().lower() or "android"
        first_unowned: int | None = None
        for slot in range(max_slots):
            if slot not in self._slot_owner:
                if first_unowned is None:
                    first_unowned = slot
                ps = PortAllocator.ports_for_slot(slot)
                if plat.startswith("ios"):
                    # slot 0 的默认 go-ios tunnel 端口（28100）可复用，不因已监听而跳过 slot 0。
                    aux_ports: tuple[int, ...] = (
                        (ps.wda_port, ps.mjpeg_port)
                        if slot == 0
                        else (ps.wda_port, ps.mjpeg_port, ps.tunnel_port)
                    )
                else:
                    aux_ports = (ps.system_port,)
                appium_ok = is_port_free(ps.appium_port) or (
                    slot == 0 and _is_reusable_appium(ps.appium_port)
                )
                if appium_ok and all(is_port_free(p) for p in aux_ports):
                    return slot, None
        if first_unowned is not None:
            return first_unowned, None
        # release() 在 ref=0 时会 pop _refs，粘滞项只留在 _by_udid / _slot_owner。
        idle = [
            u for u in self._by_udid
            if int(self._refs.get(u) or 0) <= 0
        ]
        for victim in idle:
            rt = self._by_udid.pop(victim, None)
            self._refs.pop(victim, None)
            if rt is not None:
                self._slot_owner.pop(rt.slot, None)
                return rt.slot, rt.ports.appium_port
        raise RuntimeError(
            f"设备隔离槽位已满（max={max_slots}），无法为 UDID={uid} 分配端口"
        )


_REGISTRY = DeviceRuntimeRegistry()


def _stop_recycled_appium(port: int) -> None:
    """槽位被新 UDID 回收后，停掉旧端口上由我们拉起的 Appium，避免串台。"""
    try:
        from ..keywords.mobile.appium_server import stop_local_appium

        stop_local_appium("127.0.0.1", int(port))
    except (ImportError, OSError, RuntimeError, TypeError, ValueError):
        pass


def acquire_device_runtime(udid: str, platform: str) -> IsolatedRuntime:
    return _REGISTRY.acquire(udid, platform)


def release_device_runtime(udid: str) -> None:
    _REGISTRY.release(udid)


_CURRENT_LEASE: contextvars.ContextVar["DeviceRuntimeLease | None"] = contextvars.ContextVar(
    "autopilot_current_device_lease", default=None)


class DeviceRuntimeLease:
    """本趟 acquire 的 UDID 引用，离开 with 时一律 release。

    若并行 worker 在 drain 超时后仍在运行（straggler），可调用
    ``defer_release_until(futures)``：离开 with 时改由后台线程等这些 future 结束再 release，
    避免新 Job 复用仍被占用的 UDID/端口。
    """

    def __init__(self) -> None:
        self._udids: list[str] = []
        self._deferred: list = []
        self._token = None

    def hold(self, udids: list[str]) -> None:
        seen = set(self._udids)
        for raw in udids:
            uid = str(raw).strip()
            if uid and uid not in seen:
                seen.add(uid)
                self._udids.append(uid)

    def defer_release_until(self, futures) -> None:
        """登记仍在运行的 future；__exit__ 时等它们结束后才 release。"""
        self._deferred.extend(f for f in futures if not f.done())

    @staticmethod
    def current() -> "DeviceRuntimeLease | None":
        return _CURRENT_LEASE.get()

    def __enter__(self) -> DeviceRuntimeLease:
        self._token = _CURRENT_LEASE.set(self)
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        if self._token is not None:
            try:
                _CURRENT_LEASE.reset(self._token)
            except ValueError:
                pass
            self._token = None
        udids, self._udids = self._udids, []
        pending = [f for f in self._deferred if not f.done()]
        self._deferred = []
        if not pending:
            for uid in udids:
                release_device_runtime(uid)
            return

        def _wait_then_release() -> None:
            from concurrent.futures import wait as _wait
            _wait(pending)
            for u in udids:
                release_device_runtime(u)

        threading.Thread(
            target=_wait_then_release, name="device-lease-deferred-release", daemon=True,
        ).start()

def peek_device_runtime(udid: str) -> IsolatedRuntime | None:
    return _REGISTRY.peek(udid)


def reset_device_runtimes_for_tests() -> None:
    _REGISTRY.reset()


def runtimes_for_vars(base_vars: dict | None) -> list[IsolatedRuntime]:
    """从 suite base_vars 解析本趟涉及的设备运行时。

    单设备上下文（含并行 worker）优先 ``__device_udid__``，避免把兄弟设备的
    Appium 一并停掉。仅当没有单机 UDID 时才展开 ``__parallel_device_udids__``。
    """
    bv = base_vars or {}
    one = str(bv.get("__device_udid__") or "").strip()
    udids: list[str] = [one] if one else []
    if not udids:
        raw = bv.get("__parallel_device_udids__")
        if isinstance(raw, (list, tuple)):
            udids = [str(u).strip() for u in raw if str(u).strip()]
    out: list[IsolatedRuntime] = []
    for uid in udids:
        rt = peek_device_runtime(uid)
        if rt is not None:
            out.append(rt)
    return out
