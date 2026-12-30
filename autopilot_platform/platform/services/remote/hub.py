"""进程内远控 WebSocket 中继。

DB 队列仍是 HTTP fallback；该 hub 只负责在线连接的低延迟投递。多 worker
部署时应保持 sticky session，未命中本进程的消息会自然回落到 DB poll。
"""

from __future__ import annotations

import asyncio
import threading
import time
from contextlib import suppress
from dataclasses import dataclass
from typing import Any
from uuid import uuid4

from fastapi import WebSocket

from ...core.redis_backplane import get_backplane

_PEER_SEND_TIMEOUT_S = 1.5


@dataclass(slots=True)
class RemoteSocket:
    websocket: WebSocket
    role: str
    participant_id: str
    connection_id: str
    loop: asyncio.AbstractEventLoop
    user_id: str = ""


class DeviceRemoteSocketHub:
    def __init__(self) -> None:
        self._guard = threading.RLock()
        self._sessions: dict[str, dict[str, RemoteSocket]] = {}
        self._session_versions: dict[str, int] = {}
        self._role_cache: dict[tuple[str, str], tuple[str, str, float, int]] = {}
        self._active_pids_cache: dict[str, tuple[frozenset[str], float, int]] = {}
        self._closed_sessions: dict[str, float] = {}

    def session_version(self, session_id: str) -> int:
        with self._guard:
            return self._session_versions.get(session_id, 0)

    def is_session_closed(self, session_id: str) -> bool:
        with self._guard:
            return session_id in self._closed_sessions

    def invalidate_session(self, session_id: str, *, closed: bool = False) -> int:
        now = time.monotonic()
        with self._guard:
            ver = self._session_versions.get(session_id, 0) + 1
            self._session_versions[session_id] = ver
            stale_keys = [
                key for key in self._role_cache if key[0] == session_id
            ]
            for key in stale_keys:
                self._role_cache.pop(key, None)
            self._active_pids_cache.pop(session_id, None)
            if closed:
                if len(self._closed_sessions) > 1024:
                    cutoff = now - 600.0
                    self._closed_sessions = {
                        sid: ts
                        for sid, ts in self._closed_sessions.items()
                        if ts >= cutoff
                    }
                self._closed_sessions[session_id] = now
            else:
                self._closed_sessions.pop(session_id, None)
            return ver

    def get_cached_role(
        self, session_id: str, user_id: str
    ) -> tuple[str, str] | None:
        if not user_id:
            return None
        now = time.monotonic()
        with self._guard:
            if session_id in self._closed_sessions:
                return ("closed", "viewer")
            entry = self._role_cache.get((session_id, user_id))
            if entry is None:
                return None
            st, role, exp, ver = entry
            if ver != self._session_versions.get(session_id, 0) or now >= exp:
                self._role_cache.pop((session_id, user_id), None)
                return None
            return st, role

    def set_cached_role(
        self,
        session_id: str,
        user_id: str,
        *,
        status: str,
        role: str,
        expected_version: int,
        ttl: float = 2.0,
    ) -> None:
        if not user_id:
            return
        with self._guard:
            if session_id in self._closed_sessions:
                return
            if self._session_versions.get(session_id, 0) != expected_version:
                return
            self._role_cache[(session_id, user_id)] = (
                status,
                role,
                time.monotonic() + max(0.05, float(ttl)),
                expected_version,
            )

    def get_cached_active_pids(self, session_id: str) -> frozenset[str] | None:
        now = time.monotonic()
        with self._guard:
            entry = self._active_pids_cache.get(session_id)
            if entry is None:
                return None
            pids, exp, ver = entry
            if ver != self._session_versions.get(session_id, 0) or now >= exp:
                self._active_pids_cache.pop(session_id, None)
                return None
            return pids

    def set_cached_active_pids(
        self,
        session_id: str,
        pids: frozenset[str],
        *,
        expected_version: int,
        ttl: float = 2.0,
    ) -> None:
        with self._guard:
            if self._session_versions.get(session_id, 0) != expected_version:
                return
            self._active_pids_cache[session_id] = (
                frozenset(pids),
                time.monotonic() + max(0.05, float(ttl)),
                expected_version,
            )

    def _schedule_close_peers(
        self,
        peers: list[RemoteSocket],
        *,
        event: dict[str, Any] | None = None,
        code: int = 1000,
        reason: str = "",
    ) -> None:
        if not peers:
            return
        by_loop: dict[asyncio.AbstractEventLoop, list[RemoteSocket]] = {}
        for peer in peers:
            by_loop.setdefault(peer.loop, []).append(peer)

        async def _deliver_and_close(targets: list[RemoteSocket]) -> None:
            for peer in targets:
                if event is not None:
                    with suppress(RuntimeError, OSError):
                        await peer.websocket.send_json(event)
                with suppress(RuntimeError, OSError):
                    if reason:
                        await peer.websocket.close(code=code, reason=reason[:120])
                    else:
                        await peer.websocket.close(code=code)

        for loop, loop_peers in by_loop.items():
            if loop.is_running():
                with suppress(RuntimeError):
                    asyncio.run_coroutine_threadsafe(
                        _deliver_and_close(loop_peers), loop
                    )

    def notify_and_close_session(
        self,
        session_id: str,
        event: dict[str, Any] | None = None,
        *,
        code: int = 1000,
        reason: str = "",
    ) -> None:
        self.invalidate_session(session_id, closed=True)
        with self._guard:
            peers = list(self._sessions.pop(session_id, {}).values())
        self._schedule_close_peers(peers, event=event, code=code, reason=reason)
        bp = get_backplane()
        if bp.is_redis_enabled():
            pub_reason = reason
            if not pub_reason and isinstance(event, dict):
                pub_reason = str(event.get("reason") or "")
            bp.publish_json(
                f"ap:remote:hub:{session_id}",
                {
                    "type": "close",
                    "session_id": session_id,
                    "reason": pub_reason,
                },
            )

    def close_participant_sockets(
        self,
        session_id: str,
        participant_id: str,
        *,
        code: int = 4403,
        reason: str = "远控参与者已离开",
    ) -> int:
        pid = (participant_id or "").strip()
        if not pid:
            return 0
        self.invalidate_session(session_id, closed=False)
        removed: list[RemoteSocket] = []
        with self._guard:
            peers = self._sessions.get(session_id)
            if peers:
                for key, peer in list(peers.items()):
                    if peer.participant_id == pid:
                        peers.pop(key, None)
                        removed.append(peer)
                if not peers:
                    self._sessions.pop(session_id, None)
        self._schedule_close_peers(removed, code=code, reason=reason)
        return len(removed)

    def close_user_sockets(
        self,
        user_id: str,
        *,
        code: int = 4401,
        reason: str = "账号已停用或无权继续远控",
    ) -> int:
        uid = (user_id or "").strip()
        if not uid:
            return 0
        removed: list[RemoteSocket] = []
        affected_sessions: set[str] = set()
        with self._guard:
            for sid, peers in list(self._sessions.items()):
                for key, peer in list(peers.items()):
                    if peer.user_id == uid:
                        peers.pop(key, None)
                        removed.append(peer)
                        affected_sessions.add(sid)
                if not peers:
                    self._sessions.pop(sid, None)
        for sid in affected_sessions:
            self.invalidate_session(sid, closed=False)
        self._schedule_close_peers(removed, code=code, reason=reason)
        return len(removed)

    async def connect(
        self,
        session_id: str,
        websocket: WebSocket,
        *,
        role: str,
        participant_id: str = "",
        connection_id: str = "",
        user_id: str = "",
        accept: bool = True,
    ) -> RemoteSocket:
        if accept:
            await websocket.accept()
        socket = RemoteSocket(
            websocket=websocket,
            role=role,
            participant_id=participant_id,
            connection_id=connection_id,
            loop=asyncio.get_running_loop(),
            user_id=user_id,
        )
        # 注册表 key 完全由服务端决定，不信任客户端 connection_id（仅作信息标签）。
        # 同一已认证主体+角色重连可替换自己的旧连接；Runner 每会话唯一。
        ident = participant_id or ("runner" if role == "runner" else uuid4().hex)
        key = f"{role}:{ident}"
        with self._guard:
            self._sessions.setdefault(session_id, {})[key] = socket
        return socket

    def disconnect(self, session_id: str, socket: RemoteSocket) -> None:
        with self._guard:
            peers = self._sessions.get(session_id)
            if not peers:
                return
            for key, current in list(peers.items()):
                if current is socket:
                    peers.pop(key, None)
            if not peers:
                self._sessions.pop(session_id, None)

    def has_target(self, session_id: str, target_role: str) -> bool:
        with self._guard:
            return any(
                peer.role == target_role
                for peer in self._sessions.get(session_id, {}).values()
            )

    def connected_browser_participant_ids(self, session_id: str) -> frozenset[str]:
        with self._guard:
            return frozenset(
                peer.participant_id
                for peer in self._sessions.get(session_id, {}).values()
                if peer.role == "browser" and peer.participant_id
            )

    async def broadcast(
        self,
        session_id: str,
        message: dict[str, Any],
        *,
        target_role: str,
        participant_id: str = "",
        exclude: RemoteSocket | None = None,
    ) -> int:
        with self._guard:
            targets = [
                peer
                for peer in self._sessions.get(session_id, {}).values()
                if peer is not exclude
                and peer.role == target_role
                and (
                    not participant_id
                    or peer.participant_id == participant_id
                    # Runner 无 participant_id，仍须收齐各路 browser offer/ice。
                    or (not peer.participant_id and peer.role == "runner")
                )
            ]
        if not targets:
            return 0

        async def _send_one(peer: RemoteSocket) -> bool:
            try:
                await asyncio.wait_for(
                    peer.websocket.send_json(message),
                    timeout=_PEER_SEND_TIMEOUT_S,
                )
                return True
            except (asyncio.TimeoutError, TimeoutError, RuntimeError, OSError):
                self.disconnect(session_id, peer)
                return False

        if len(targets) == 1:
            return 1 if await _send_one(targets[0]) else 0
        results = await asyncio.gather(
            *(_send_one(peer) for peer in targets),
            return_exceptions=True,
        )
        return sum(1 for item in results if item is True)

    async def broadcast_bytes(
        self,
        session_id: str,
        payload: bytes,
        *,
        target_role: str,
        exclude: RemoteSocket | None = None,
    ) -> int:
        with self._guard:
            targets = [
                peer
                for peer in self._sessions.get(session_id, {}).values()
                if peer is not exclude and peer.role == target_role
            ]
        if not targets:
            return 0

        async def _send_one(peer: RemoteSocket) -> bool:
            try:
                await asyncio.wait_for(
                    peer.websocket.send_bytes(payload),
                    timeout=_PEER_SEND_TIMEOUT_S,
                )
                return True
            except (
                asyncio.TimeoutError,
                TimeoutError,
                RuntimeError,
                OSError,
                AttributeError,
            ):
                self.disconnect(session_id, peer)
                return False

        if len(targets) == 1:
            return 1 if await _send_one(targets[0]) else 0
        results = await asyncio.gather(
            *(_send_one(peer) for peer in targets),
            return_exceptions=True,
        )
        return sum(1 for item in results if item is True)

    def publish(
        self,
        session_id: str,
        message: dict[str, Any],
        *,
        target_role: str,
        participant_id: str = "",
    ) -> bool:
        """供同步 REST service/Runner 线程调用；命中在线 WS 返回 True。"""
        with self._guard:
            loops = {
                peer.loop
                for peer in self._sessions.get(session_id, {}).values()
                if peer.role == target_role
                and (
                    not participant_id
                    or peer.participant_id == participant_id
                    or (not peer.participant_id and peer.role == "runner")
                )
            }
        if not loops:
            return False
        for loop in loops:
            asyncio.run_coroutine_threadsafe(
                self.broadcast(
                    session_id,
                    message,
                    target_role=target_role,
                    participant_id=participant_id,
                ),
                loop,
            )
        return True

    async def close_session(self, session_id: str, code: int = 1000) -> None:
        self.invalidate_session(session_id, closed=True)
        with self._guard:
            peers = list(self._sessions.pop(session_id, {}).values())
        for peer in peers:
            try:
                await peer.websocket.close(code=code)
            except (RuntimeError, OSError):
                pass


_SOCKET_HUB = DeviceRemoteSocketHub()


def get_remote_socket_hub() -> DeviceRemoteSocketHub:
    return _SOCKET_HUB
