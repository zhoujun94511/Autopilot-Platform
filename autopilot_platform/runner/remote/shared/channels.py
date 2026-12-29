"""Runner 侧 Platform 远控通道适配器。

把 Hub 对 PlatformClient 的调用收敛为会话级组件，Android/iOS backend
无需感知 URL 与 session_id 拼接。
"""

from __future__ import annotations

import base64
import logging
import time
from typing import Any, Protocol

from .frame_bus import build_frame_message, pack_binary_frame
from .ws_client import RunnerRemoteWebSocket

_log = logging.getLogger(__name__)
_HTTP_MEDIA_IDLE_DRAIN_INTERVAL_S = 2.0
_HTTP_SIGNALING_IDLE_DRAIN_INTERVAL_S = 2.0


class RemoteChannelClient(Protocol):
    def post_remote_signaling(
        self, session_id: str, path: str, body: dict[str, Any]
    ) -> None: ...

    def poll_remote_signaling(self, session_id: str) -> dict[str, Any]: ...

    def post_remote_media(self, session_id: str, body: dict[str, Any]) -> None: ...

    def poll_remote_media(self, session_id: str) -> dict[str, Any]: ...

    def post_remote_device_logs(
        self, session_id: str, body: dict[str, Any]
    ) -> None: ...


class RemoteChannels:
    """绑定单个 session_id 的信令与媒体通道。"""

    def __init__(self, client: RemoteChannelClient, session_id: str) -> None:
        self._client = client
        self.session_id = session_id
        self.hevc_needs_key = False
        self._ws: RunnerRemoteWebSocket | None = None
        self._drained_ws_epoch = -1
        self._next_http_media_drain_at = 0.0
        self._drained_sig_ws_epoch = -1
        self._next_http_sig_drain_at = 0.0
        base_url = str(getattr(client, "base_url", "") or "")
        api_token = str(getattr(client, "api_token", "") or "")
        if base_url and api_token:
            self._ws = RunnerRemoteWebSocket(base_url, api_token, session_id)
            self._ws.start()

    def close(self) -> None:
        if self._ws is not None:
            self._ws.close()
            self._ws = None

    def post_signaling(self, path: str, body: dict[str, Any]) -> None:
        sent = False
        if self._ws is not None:
            sent = self._ws.send(
                "signaling",
                path.strip("/"),
                body,
                participant_id=str(body.get("participant_id") or ""),
            )
        if not sent:
            self._client.post_remote_signaling(self.session_id, path, body)

    def poll_signaling(self) -> list[dict[str, Any]]:
        messages: list[dict[str, Any]] = []
        ws_connected = False
        need_http_drain = True
        if self._ws is not None:
            ws_connected = self._ws.connected
            messages.extend(self._ws.drain_signaling())
            if ws_connected:
                now = time.monotonic()
                raw_epoch = getattr(self._ws, "connect_epoch", None)
                if type(raw_epoch) is int and raw_epoch > 0:
                    need_http_drain = (
                        raw_epoch != self._drained_sig_ws_epoch
                        or now >= self._next_http_sig_drain_at
                    )
                else:
                    need_http_drain = now >= self._next_http_sig_drain_at
        if need_http_drain:
            if ws_connected:
                try:
                    out = self._client.poll_remote_signaling(self.session_id) or {}
                    http_msgs = list(out.get("messages") or [])
                except Exception as exc:  # noqa: BLE001
                    _log.debug("http signaling drain while ws connected: %s", exc)
                    http_msgs = []
                else:
                    raw_epoch = (
                        getattr(self._ws, "connect_epoch", None)
                        if self._ws is not None
                        else None
                    )
                    if type(raw_epoch) is int:
                        self._drained_sig_ws_epoch = raw_epoch
                    self._next_http_sig_drain_at = time.monotonic() + (
                        0.2 if http_msgs else _HTTP_SIGNALING_IDLE_DRAIN_INTERVAL_S
                    )
                messages.extend(http_msgs)
            else:
                out = self._client.poll_remote_signaling(self.session_id) or {}
                messages.extend(list(out.get("messages") or []))
        return messages

    def post_media(self, body: dict[str, Any]) -> bool:
        name = str(body.get("type") or "media")
        if name == "hevc":
            packet = body.get("packet")
            if not isinstance(packet, (bytes, bytearray)) or not packet or self._ws is None:
                return False
            if not self._ws.send_hevc(bytes(packet)):
                self.hevc_needs_key = True
                return False
            return True
        packed = _binary_frame_from_body(body) if name == "frame" else None
        if packed is not None and self._ws is not None:
            if self._ws.send_binary(packed, drop_if_busy=True):
                return True
            if self._ws.connected:
                return True
        if packed is not None:
            jpeg = body.get("jpeg")
            if isinstance(jpeg, (bytes, bytearray)) and jpeg:
                self._client.post_remote_media(
                    self.session_id,
                    build_frame_message(
                        bytes(jpeg),
                        width=int(body.get("width") or 0),
                        height=int(body.get("height") or 0),
                        mime=str(body.get("mime") or "image/jpeg"),
                    ),
                )
                return True
        drop_frame = name == "frame"
        if self._ws is not None:
            if self._ws.send("media", name, body, drop_if_busy=drop_frame):
                return True
            if drop_frame and self._ws.connected:
                return True
        self._client.post_remote_media(self.session_id, body)
        return True

    def poll_media(self) -> list[dict[str, Any]]:
        messages: list[dict[str, Any]] = []
        ws_connected = False
        need_http_drain = True
        if self._ws is not None:
            ws_connected = self._ws.connected
            if ws_connected:
                raw_epoch = getattr(self._ws, "connect_epoch", None)
                if type(raw_epoch) is int and raw_epoch > 0:
                    now = time.monotonic()
                    drained = int(getattr(self, "_drained_ws_epoch", -1))
                    next_drain = float(getattr(self, "_next_http_media_drain_at", 0.0))
                    need_http_drain = raw_epoch != drained or now >= next_drain
                else:
                    need_http_drain = False
        if need_http_drain:
            http_msgs: list[dict[str, Any]] = []
            if ws_connected:
                try:
                    out = self._client.poll_remote_media(self.session_id) or {}
                    http_msgs = list(out.get("messages") or [])
                except Exception as exc:  # noqa: BLE001
                    _log.debug("http media drain while ws connected: %s", exc)
                else:
                    raw_epoch = getattr(self._ws, "connect_epoch", None) if self._ws is not None else None
                    if type(raw_epoch) is int:
                        self._drained_ws_epoch = raw_epoch
                    self._next_http_media_drain_at = time.monotonic() + (
                        0.2 if http_msgs else _HTTP_MEDIA_IDLE_DRAIN_INTERVAL_S
                    )
            else:
                out = self._client.poll_remote_media(self.session_id) or {}
                http_msgs = list(out.get("messages") or [])
            messages.extend(http_msgs)
        if self._ws is not None:
            messages.extend(self._ws.drain("media"))
            messages.extend(self._ws.drain("command"))
        return messages

    def post_device_logs(self, lines: list[str]) -> None:
        """设备日志火管：始终走独立 HTTP，禁止混入 media/WS 画面通道。"""
        if not lines:
            return
        poster = getattr(self._client, "post_remote_device_logs", None)
        if poster is None:
            raise RuntimeError("Platform 客户端未实现设备日志投递")
        poster(self.session_id, {"lines": list(lines)})


def _binary_frame_from_body(body: dict[str, Any]) -> bytes | None:
    width = int(body.get("width") or 0)
    height = int(body.get("height") or 0)
    mime = str(body.get("mime") or "image/jpeg")
    jpeg = body.get("jpeg")
    if isinstance(jpeg, (bytes, bytearray)) and jpeg:
        return pack_binary_frame(bytes(jpeg), width=width, height=height, mime=mime)
    b64 = body.get("data_b64")
    if not isinstance(b64, str) or not b64.strip():
        return None
    try:
        raw = base64.b64decode(b64)
    except (ValueError, TypeError):
        return None
    if not raw:
        return None
    return pack_binary_frame(raw, width=width, height=height, mime=mime)
