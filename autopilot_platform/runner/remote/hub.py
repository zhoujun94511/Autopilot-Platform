"""Runner 远控会话中枢：拉取 Platform pending 指令并拉起 Android/iOS 会话。"""

from __future__ import annotations

import logging
import threading
import time
from typing import Any, Protocol, cast

from .capacity import max_concurrent_remote
from .prewarm import prewarm_android_scrcpy
from .shared.channels import RemoteChannels

_log = logging.getLogger(__name__)
_REAP_UDID_WAIT_TIMEOUT_S = 4.0


def _clone_session_client(
    client: RemotePlatformClient,
) -> tuple[RemotePlatformClient, bool]:
    """为每个远控会话克隆独立的 PlatformClient，避免跨线程共享 httpx.Client。"""
    from ..client import PlatformClient

    if type(client) is PlatformClient:
        return (
            cast(
                RemotePlatformClient,
                PlatformClient(client.base_url, client.api_token),
            ),
            True,
        )
    return client, False


class RemotePlatformClient(Protocol):
    def list_remote_commands(self, runner_id: str = "") -> list[dict[str, Any]]: ...

    def list_prewarm_hints(self, runner_id: str = "") -> list[dict[str, Any]]: ...

    def post_remote_signaling(
        self, session_id: str, path: str, body: dict[str, Any]
    ) -> None: ...

    def poll_remote_signaling(self, session_id: str) -> dict[str, Any]: ...

    def post_remote_media(self, session_id: str, body: dict[str, Any]) -> None: ...

    def poll_remote_media(self, session_id: str) -> dict[str, Any]: ...

    def post_remote_device_logs(
        self, session_id: str, body: dict[str, Any]
    ) -> None: ...

    def report_remote_status(
        self,
        session_id: str,
        *,
        status: str,
        error_message: str = "",
        capabilities: list[str] | None = None,
    ) -> None: ...


class RemoteSessionHub:
    """按 session_id 管理本机远控会话。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._sync_lock = threading.Lock()
        self._sessions: dict[str, Any] = {}
        self._last_wanted: frozenset[str] = frozenset()
        self._reaping_udids: dict[str, threading.Event] = {}

    def active_session_count(self) -> int:
        with self._lock:
            return len(self._sessions)

    def sync(self, client: RemotePlatformClient, *, runner_id: str = "") -> None:
        with self._sync_lock:
            self._sync_locked(client, runner_id=runner_id)

    def _sync_locked(
        self, client: RemotePlatformClient, *, runner_id: str = ""
    ) -> None:
        t0 = time.monotonic()
        try:
            commands = client.list_remote_commands(runner_id) or []
        except Exception as exc:  # noqa: BLE001
            print(f"[runner] remote-commands error: {exc}", flush=True)
            return

        wanted = {str(c.get("session_id") or "") for c in commands}
        wanted.discard("")
        wanted_frozen = frozenset(wanted)
        with self._lock:
            changed = wanted_frozen != self._last_wanted
            if changed:
                self._last_wanted = wanted_frozen
        if changed:
            print(
                f"[runner] remote-commands n={len(wanted)} "
                f"({time.monotonic() - t0:.2f}s)",
                flush=True,
            )

        limit = max_concurrent_remote()
        to_stop: list[tuple[str, str, Any, threading.Event | None]] = []
        to_start: list[tuple[str, str, str, Any]] = []
        candidates: list[dict[str, Any]] = []
        with self._lock:
            for sid, sess in list(self._sessions.items()):
                if sid not in wanted:
                    self._sessions.pop(sid, None)
                    udid = str(getattr(sess, "udid", "") or "")
                    ev = threading.Event() if udid else None
                    if udid and ev is not None:
                        self._reaping_udids[udid] = ev
                    to_stop.append((sid, udid, sess, ev))

            for cmd in commands:
                sid = str(cmd.get("session_id") or "")
                if not sid:
                    continue
                existing = self._sessions.get(sid)
                if existing is not None:
                    alive_fn = getattr(existing, "is_alive", None)
                    if callable(alive_fn) and not alive_fn():
                        print(
                            f"[runner] remote respawn dead sid={sid[:12]}",
                            flush=True,
                        )
                        self._sessions.pop(sid, None)
                        udid = str(getattr(existing, "udid", "") or "")
                        ev = threading.Event() if udid else None
                        if udid and ev is not None:
                            self._reaping_udids[udid] = ev
                        to_stop.append((sid, udid, existing, ev))
                    else:
                        continue
                candidates.append(cmd)

        if to_stop:
            def _reap_stopped(
                items: list[tuple[str, str, Any, threading.Event | None]],
            ) -> None:
                for sid, udid, sess, done_ev in items:
                    try:
                        try:
                            sess.stop()
                        except Exception as exc:  # noqa: BLE001
                            _log.debug("stop session %s: %s", sid, exc)
                        try:
                            remote_channels = getattr(sess, "remote_channels", None)
                            if remote_channels is not None:
                                remote_channels.close()
                        except Exception as exc:  # noqa: BLE001
                            _log.debug("close channels %s: %s", sid, exc)
                        owned_client = getattr(sess, "_owned_platform_client", None)
                        if owned_client is not None:
                            try:
                                owned_client.close()
                            except Exception as exc:  # noqa: BLE001
                                _log.debug("close session client %s: %s", sid, exc)
                    finally:
                        if done_ev is not None:
                            done_ev.set()
                        if udid and done_ev is not None:
                            with self._lock:
                                if self._reaping_udids.get(udid) is done_ev:
                                    self._reaping_udids.pop(udid, None)

            reaper = threading.Thread(
                target=_reap_stopped,
                args=(to_stop,),
                name="remote-session-reaper",
                daemon=True,
            )
            reaper.start()
            reaper.join(timeout=0.5)

        deferred = 0
        for cmd in candidates:
            sid = str(cmd.get("session_id") or "")
            platform = str(cmd.get("platform") or "").lower()
            udid = str(cmd.get("udid") or "")
            status = str(cmd.get("status") or "")
            if not sid or not udid or status not in ("pending", "ready", "connected"):
                continue

            with self._lock:
                reap_ev = self._reaping_udids.get(udid)
            if reap_ev is not None and not reap_ev.is_set():
                reap_ev.wait(timeout=_REAP_UDID_WAIT_TIMEOUT_S)
                if not reap_ev.is_set():
                    _log.warning(
                        "remote respawn deferred sid=%s udid=%s: previous teardown still active",
                        sid[:12],
                        udid[:12],
                    )
                    continue

            with self._lock:
                if sid in self._sessions:
                    continue
                if len(self._sessions) >= limit:
                    deferred += 1
                    continue
                sess = self._spawn(
                    client,
                    sid,
                    udid,
                    platform,
                    ice_servers=list(cmd.get("ice_servers") or []),
                )
                if sess is not None:
                    self._sessions[sid] = sess
                    to_start.append((sid, platform, udid, sess))
                    print(
                        f"[runner] remote spawn sid={sid[:12]} "
                        f"platform={platform} udid={udid[:12]} "
                        f"({len(self._sessions)}/{limit})",
                        flush=True,
                    )
        if deferred:
            print(
                f"[runner] remote capacity defer n={deferred} "
                f"(active={self.active_session_count()}/{limit})",
                flush=True,
            )

        for _sid, platform, udid, sess in to_start:
            if platform == "android":
                threading.Thread(
                    target=prewarm_android_scrcpy,
                    args=(udid,),
                    name=f"remote-prewarm-{udid[:8]}",
                    daemon=True,
                ).start()
            try:
                sess.start()
            except Exception as exc:  # noqa: BLE001
                _log.warning("start remote session failed: %s", exc)

    @staticmethod
    def _spawn(
        client: RemotePlatformClient,
        session_id: str,
        udid: str,
        platform: str,
        ice_servers: list[dict[str, Any]] | None = None,
    ) -> Any:
        session_client, owns_client = _clone_session_client(client)

        def report(status: str, error: str = "") -> None:
            try:
                session_client.report_remote_status(
                    session_id, status=status, error_message=error or ""
                )
            except Exception as exc:  # noqa: BLE001
                _log.debug("report_remote_status: %s", exc)

        channels = RemoteChannels(session_client, session_id)

        if platform == "android":
            from .android.session import AndroidRemoteSession
            from .android.cold_start_trace import mark

            mark(
                "hub.spawn.android",
                udid=udid,
                session_id=session_id[:12],
            )

            session = AndroidRemoteSession(
                session_id=session_id,
                udid=udid,
                post_signaling=channels.post_signaling,
                poll_signaling=channels.poll_signaling,
                poll_media=channels.poll_media,
                report_status=report,
                post_media=channels.post_media,
                ice_servers=list(ice_servers or []),
            )
            session.remote_channels = channels
            if owns_client:
                session._owned_platform_client = session_client
            return session

        if platform == "ios":
            from .ios.session import IosRemoteSession

            session = IosRemoteSession(
                session_id=session_id,
                udid=udid,
                post_media=channels.post_media,
                poll_media=channels.poll_media,
                report_status=report,
            )
            session.remote_channels = channels
            if owns_client:
                session._owned_platform_client = session_client
            return session

        channels.close()
        report("failed", f"unsupported platform: {platform}")
        if owns_client:
            try:
                getattr(session_client, "close", lambda: None)()
            except Exception as exc:  # noqa: BLE001
                _log.debug("close unsupported session client: %s", exc)
        return None


_HUB: RemoteSessionHub | None = None


def get_hub() -> RemoteSessionHub:
    global _HUB
    if _HUB is None:
        _HUB = RemoteSessionHub()
    return _HUB
