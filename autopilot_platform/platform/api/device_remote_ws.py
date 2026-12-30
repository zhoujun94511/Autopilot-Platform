"""远控原生 WebSocket：信令、iOS 媒体、命令与事件统一中继（零长持数据库连接）。"""

from __future__ import annotations

import asyncio
import json
import logging
from types import SimpleNamespace
from typing import Any, Callable, TypeVar
from uuid import uuid4

from fastapi import APIRouter, HTTPException, WebSocket, WebSocketDisconnect
from sqlalchemy.orm import Session

from autopilot_platform.runner.remote.shared.frame_bus import (
    FRAME_MAGIC,
    FRAME_VERSION,
    MAX_BINARY_FRAME_BYTES,
)

from ..auth import (
    AuthContext,
    auth_from_device_remote_token,
    auth_runner_api_token,
)
from ..core import api_messages as msg
from ..core.db import init_db, session_factory
from ..core.models import DeviceRemoteParticipantRow, UserRow, db_get
from ..core.settings import is_production
from ..services.remote import sessions as remote_svc
from ..services.remote.hub import (
    DeviceRemoteSocketHub,
    RemoteSocket,
    get_remote_socket_hub,
)

router = APIRouter(tags=["device-remote-ws"])
_log = logging.getLogger(__name__)

_BROWSER_AUTH_TIMEOUT_S = 5.0
_BROWSER_CHANNELS = frozenset({"signaling", "media", "command"})
_BROWSER_SIGNALING_TYPES = frozenset({"offer", "ice", "participant.left"})
_ROLE_CACHE_TTL_S = 2.0
_T = TypeVar("_T")


def _open_short_db() -> Session:
    factory = session_factory()
    if factory is None:
        init_db()
        factory = session_factory()
    if factory is None:
        raise RuntimeError("database session factory not initialized")
    return factory()


def _run_with_short_db(fn: Callable[[Session], _T]) -> _T:
    db = _open_short_db()
    try:
        return fn(db)
    finally:
        db.close()


def _runner_handshake_sync(
    api_token: str, session_id: str
) -> tuple[AuthContext, Any]:
    def _work(db: Session) -> tuple[AuthContext, Any]:
        auth = auth_runner_api_token(api_token, db)
        info = remote_svc.get_remote_session(db, session_id, auth)
        if info.status not in remote_svc._ACTIVE:
            raise PermissionError("远控会话已结束")
        return auth, info

    return _run_with_short_db(_work)


def _verify_live_ws_user(
    db: Session, auth: AuthContext, hub: DeviceRemoteSocketHub
) -> None:
    if auth.kind != "user":
        return
    uid = (auth.user_id or "").strip()
    user = db_get(db, UserRow, uid) if uid else None
    if user is None or user.disabled:
        if uid:
            hub.close_user_sockets(uid)
        raise PermissionError(msg.AUTH_USER_DISABLED)
    auth.role = str(user.role or "operator")


def _browser_session_handshake_sync(
    session_id: str,
    auth: AuthContext,
    hub: DeviceRemoteSocketHub,
) -> Any:
    ver = hub.session_version(session_id)

    def _work(db: Session) -> Any:
        _verify_live_ws_user(db, auth, hub)
        info = remote_svc.get_remote_session(db, session_id, auth)
        if info.status not in remote_svc._ACTIVE:
            hub.invalidate_session(session_id, closed=True)
            raise PermissionError("远控会话已结束")
        return info

    info = _run_with_short_db(_work)
    hub.set_cached_role(
        session_id,
        auth.user_id,
        status=info.status,
        role=info.participant_role,
        expected_version=ver,
        ttl=_ROLE_CACHE_TTL_S,
    )
    return info


def _browser_token_from_query(websocket: WebSocket) -> str:
    return (websocket.query_params.get("access_token") or "").strip()


def _extract_browser_token(message: dict) -> str:
    if str(message.get("type") or "") == "auth":
        return str(
            message.get("access_token")
            or (message.get("payload") or {}).get("access_token")
            or ""
        ).strip()
    if str(message.get("name") or "") == "auth":
        payload = message.get("payload")
        if isinstance(payload, dict):
            return str(payload.get("access_token") or "").strip()
        return str(message.get("access_token") or "").strip()
    return ""


async def _browser_authenticate(
    websocket: WebSocket,
    session_id: str,
) -> tuple[AuthContext, str]:
    """优先首帧 auth；query access_token 仅作兼容回退（会进代理日志）。"""
    query_token = _browser_token_from_query(websocket)
    if query_token:
        if is_production():
            raise HTTPException(
                status_code=401,
                detail="生产环境禁止 query access_token，请使用首帧 auth",
            )
        _log.warning(
            "device-remote WS used query access_token session=%s (prefer first-frame auth)",
            session_id[:12],
        )
        return auth_from_device_remote_token(query_token, session_id), "query"

    try:
        raw = await asyncio.wait_for(
            websocket.receive_json(),
            timeout=_BROWSER_AUTH_TIMEOUT_S,
        )
    except (asyncio.TimeoutError, WebSocketDisconnect) as exc:
        raise HTTPException(status_code=401, detail="远控 WS 鉴权超时") from exc
    except (ValueError, KeyError, RuntimeError) as exc:
        raise HTTPException(status_code=401, detail="远控 WS 鉴权帧无效") from exc
    if not isinstance(raw, dict):
        raise HTTPException(status_code=401, detail="远控 WS 鉴权帧无效")
    token = _extract_browser_token(raw)
    if not token:
        raise HTTPException(status_code=401, detail="远控 WS 缺少 access_token")
    return auth_from_device_remote_token(token, session_id), "first_frame"


async def _safe_close(websocket: WebSocket, *, code: int, reason: str) -> None:
    try:
        await websocket.close(code=code, reason=reason[:120])
    except (RuntimeError, OSError, WebSocketDisconnect):
        pass


def _parse_ws_json_object(text: Any) -> dict[str, Any] | None:
    try:
        parsed = json.loads(text)
    except (TypeError, ValueError, json.JSONDecodeError):
        return None
    return parsed if isinstance(parsed, dict) else None


def _envelope_payload(message: dict[str, Any]) -> dict[str, Any]:
    raw = message.get("payload")
    if isinstance(raw, dict):
        return raw
    payload: dict[str, Any] = {}
    message["payload"] = payload
    return payload


async def _send_ws_error(
    websocket: WebSocket,
    *,
    name: str = "",
    request_id: str = "",
    participant_id: str = "",
    error_code: str,
    error_message: str,
) -> None:
    await websocket.send_json(
        {
            "channel": "event",
            "type": "error",
            "name": name,
            "request_id": request_id,
            "participant_id": participant_id,
            "payload": {},
            "error_code": error_code,
            "error_message": error_message,
        }
    )


async def _live_session_or_close(
    websocket: WebSocket,
    hub: DeviceRemoteSocketHub,
    session_id: str,
    auth: AuthContext,
    *,
    participant_id: str = "",
) -> Any | None:
    if hub.is_session_closed(session_id):
        await _safe_close(websocket, code=4403, reason="远控会话已结束")
        return None
    cache_key = auth.user_id or f"runner:{auth.runner_id or 'global'}"
    cached = hub.get_cached_role(session_id, cache_key)
    if cached is not None:
        cached_status, cached_role = cached
        if cached_status not in remote_svc._ACTIVE:
            await _safe_close(websocket, code=4403, reason="远控会话已结束")
            return None
        return SimpleNamespace(
            status=cached_status,
            participant_role=cached_role,
        )

    ver = hub.session_version(session_id)

    def _check_sync(db: Session) -> Any:
        _verify_live_ws_user(db, auth, hub)
        if participant_id:
            part = db_get(db, DeviceRemoteParticipantRow, participant_id)
            if (
                part is None
                or part.session_id != session_id
                or part.status not in remote_svc._PARTICIPANT_ACTIVE
            ):
                raise PermissionError("远控参与者已离开")
        return remote_svc.get_remote_session(db, session_id, auth)

    try:
        live = await asyncio.to_thread(_run_with_short_db, _check_sync)
    except (PermissionError, LookupError) as exc:
        await _safe_close(websocket, code=4403, reason=str(exc))
        return None
    if live.status not in remote_svc._ACTIVE:
        hub.invalidate_session(session_id, closed=True)
        await _safe_close(websocket, code=4403, reason="远控会话已结束")
        return None
    hub.set_cached_role(
        session_id,
        cache_key,
        status=live.status,
        role=live.participant_role,
        expected_version=ver,
        ttl=_ROLE_CACHE_TTL_S,
    )
    return live


def _all_active_browsers_on_ws(
    hub: DeviceRemoteSocketHub, session_id: str
) -> bool:
    """命中缓存且全部活跃参与者均在 WS 上时，跳过帧落库的 DB 事务。"""
    ws_ids = hub.connected_browser_participant_ids(session_id)
    if not ws_ids:
        return False
    cached_active = hub.get_cached_active_pids(session_id)
    if cached_active is None or not cached_active:
        return False
    return cached_active.issubset(ws_ids)


@router.websocket("/device-remote-sessions/{session_id}/ws")
async def device_remote_websocket(
    websocket: WebSocket,
    session_id: str,
) -> None:
    role = (websocket.query_params.get("role") or "browser").strip().lower()
    if role not in {"browser", "runner"}:
        await websocket.close(code=4400, reason="invalid role")
        return

    connection_id = websocket.query_params.get("connection_id", "") or uuid4().hex
    hub = get_remote_socket_hub()
    socket: RemoteSocket | None = None
    participant_id = ""
    auth_via = "header"

    try:
        if role == "runner":
            api_token = websocket.headers.get("x-api-token", "")
            auth, _ = await asyncio.to_thread(
                _runner_handshake_sync, api_token, session_id
            )
            socket = await hub.connect(
                session_id,
                websocket,
                role=role,
                participant_id="",
                connection_id=connection_id,
            )
        else:
            # 先 accept，完成首帧鉴权与会话校验后再加入广播 Hub，避免未鉴权连接收到画面帧。
            await websocket.accept()
            auth, auth_via = await _browser_authenticate(websocket, session_id)
            session_info = await asyncio.to_thread(
                _browser_session_handshake_sync, session_id, auth, hub
            )
            participant_id = session_info.participant_id or ""
            socket = await hub.connect(
                session_id,
                websocket,
                role=role,
                participant_id=participant_id,
                connection_id=connection_id,
                user_id=auth.user_id,
                accept=False,
            )
    except HTTPException as exc:
        if socket is not None:
            hub.disconnect(session_id, socket)
        await _safe_close(websocket, code=4401, reason=str(exc.detail))
        return
    except PermissionError as exc:
        if socket is not None:
            hub.disconnect(session_id, socket)
        await _safe_close(websocket, code=4403, reason=str(exc))
        return
    except LookupError as exc:
        if socket is not None:
            hub.disconnect(session_id, socket)
        await _safe_close(websocket, code=4404, reason=str(exc))
        return

    await websocket.send_json(
        {
            "channel": "event",
            "type": "event",
            "name": "transport.ready",
            "request_id": "",
            "participant_id": participant_id,
            "payload": {
                "transport": "ws",
                "connection_id": connection_id,
                "role": role,
                "auth_via": auth_via if role == "browser" else "header",
            },
        }
    )
    if role == "browser":
        try:
            flushed = await asyncio.to_thread(
                _run_with_short_db,
                lambda db: remote_svc.flush_browser_signaling_queue(
                    db,
                    session_id,
                    participant_id=participant_id,
                ),
            )
            if flushed:
                _log.info(
                    "device-remote WS flushed %s signaling message(s) session=%s",
                    flushed,
                    session_id[:12],
                )
        except Exception as flush_err:  # noqa: BLE001
            _log.debug("signaling flush on connect: %s", flush_err)
    try:
        while True:
            incoming = await websocket.receive()
            if incoming.get("type") == "websocket.disconnect":
                raise WebSocketDisconnect(incoming.get("code") or 1000)
            if hub.is_session_closed(session_id):
                await _safe_close(websocket, code=4403, reason="远控会话已结束")
                return
            raw_bytes = incoming.get("bytes")
            if raw_bytes is not None:
                if role != "runner":
                    continue
                if (
                    not isinstance(raw_bytes, (bytes, bytearray))
                    or len(raw_bytes) < 10
                    or len(raw_bytes) > MAX_BINARY_FRAME_BYTES
                ):
                    continue
                # 仅校验 APJF v1 10 字节头与类型字节，避免热路径复制整帧视频载荷。
                if raw_bytes[:4] != FRAME_MAGIC or raw_bytes[4] != FRAME_VERSION:
                    continue
                is_hevc = raw_bytes[5] in (2, 3)
                packed = raw_bytes if isinstance(raw_bytes, bytes) else bytes(raw_bytes)
                delivered = await hub.broadcast_bytes(
                    session_id,
                    packed,
                    target_role="browser",
                    exclude=socket,
                )
                if is_hevc:
                    continue
                if not delivered:
                    await asyncio.to_thread(
                        _run_with_short_db,
                        lambda db, p=packed: remote_svc.enqueue_ws_binary_frame_fallback(
                            db, session_id, auth, p
                        ),
                    )
                elif not _all_active_browsers_on_ws(hub, session_id):
                    await asyncio.to_thread(
                        _run_with_short_db,
                        lambda db, p=packed: remote_svc.maybe_persist_http_browser_binary_frame(
                            db, session_id, auth, p
                        ),
                    )
                continue
            text = incoming.get("text")
            if not text:
                continue
            message = _parse_ws_json_object(text)
            if message is None:
                continue
            if message.get("type") == "ping":
                live = await _live_session_or_close(
                    websocket,
                    hub,
                    session_id,
                    auth,
                    participant_id=participant_id if role == "browser" else "",
                )
                if live is None:
                    return
                await websocket.send_json(
                    {
                        **message,
                        "type": "pong",
                        "name": "transport.pong",
                    }
                )
                continue
            channel = str(message.get("channel") or "").strip()
            if role == "browser":
                if channel not in _BROWSER_CHANNELS:
                    await _send_ws_error(
                        websocket,
                        name=str(message.get("name") or ""),
                        request_id=str(message.get("request_id") or ""),
                        participant_id=participant_id,
                        error_code="invalid_request",
                        error_message="不支持的远控通道",
                    )
                    continue
                live = await _live_session_or_close(
                    websocket,
                    hub,
                    session_id,
                    auth,
                    participant_id=participant_id,
                )
                if live is None:
                    return
                if channel in {"media", "command"}:
                    if live.participant_role != "controller":
                        allow_readonly = (
                            channel == "command"
                            and remote_svc.viewer_may_issue_envelope(message)
                            and remote_svc.canonicalize_viewer_envelope(message)
                        )
                        if not allow_readonly:
                            await _send_ws_error(
                                websocket,
                                name=str(message.get("name") or ""),
                                request_id=str(message.get("request_id") or ""),
                                participant_id=participant_id,
                                error_code="forbidden",
                                error_message="旁观者为只读，不能控制设备",
                            )
                            continue
                message["from_role"] = role
                # 禁止客户端伪造他人 participant_id / 把旁观标成 controller。
                message["participant_id"] = participant_id
                payload = _envelope_payload(message)
                payload["participant_id"] = participant_id
                if channel == "signaling":
                    message.pop("t", None)
                    payload.pop("t", None)
                    top_name = str(message.get("name") or "").strip().lower()
                    payload_type = str(payload.get("type") or "").strip().lower()
                    sig_type = payload_type or top_name
                    if (
                        (top_name and top_name not in _BROWSER_SIGNALING_TYPES)
                        or (
                            payload_type
                            and payload_type not in _BROWSER_SIGNALING_TYPES
                        )
                        or sig_type not in _BROWSER_SIGNALING_TYPES
                    ):
                        await _send_ws_error(
                            websocket,
                            name=str(message.get("name") or ""),
                            request_id=str(message.get("request_id") or ""),
                            participant_id=participant_id,
                            error_code="invalid_request",
                            error_message="非法信令消息类型",
                        )
                        continue
                    message["name"] = sig_type
                    payload["type"] = sig_type
                    payload["participant_role"] = live.participant_role
                    message["participant_role"] = live.participant_role
            else:
                message["from_role"] = role
                raw_pid = str(message.get("participant_id") or "").strip()
                if not raw_pid:
                    inner_payload = message.get("payload")
                    if isinstance(inner_payload, dict):
                        raw_pid = str(inner_payload.get("participant_id") or "").strip()
                message["participant_id"] = raw_pid
            target = "runner" if role == "browser" else "browser"
            delivered = await hub.broadcast(
                session_id,
                message,
                target_role=target,
                participant_id=str(message.get("participant_id") or ""),
                exclude=socket,
            )
            if not delivered:
                try:
                    await asyncio.to_thread(
                        _run_with_short_db,
                        lambda db, m=message, tgt=target: remote_svc.enqueue_ws_fallback(
                            db,
                            session_id,
                            auth,
                            m,
                            target_role=tgt,
                        ),
                    )
                except PermissionError as exc:
                    if role == "browser":
                        await _send_ws_error(
                            websocket,
                            name=str(message.get("name") or ""),
                            request_id=str(message.get("request_id") or ""),
                            participant_id=participant_id,
                            error_code="forbidden",
                            error_message=str(exc),
                        )
                except LookupError as exc:
                    await _safe_close(websocket, code=4404, reason=str(exc))
                    return
                except ValueError as exc:
                    if role == "browser":
                        await _send_ws_error(
                            websocket,
                            name=str(message.get("name") or ""),
                            request_id=str(message.get("request_id") or ""),
                            participant_id=participant_id,
                            error_code="invalid_request",
                            error_message=str(exc),
                        )
            elif role == "runner" and target == "browser":
                if remote_svc.is_ws_command_reply(message):
                    try:
                        await asyncio.to_thread(
                            _run_with_short_db,
                            lambda db, m=message: remote_svc.persist_ws_command_reply(
                                db, session_id, auth, m
                            ),
                        )
                    except (LookupError, PermissionError, ValueError) as persist_err:
                        _log.debug("persist ws command reply: %s", persist_err)
                elif not _all_active_browsers_on_ws(hub, session_id):
                    await asyncio.to_thread(
                        _run_with_short_db,
                        lambda db, m=message: remote_svc.maybe_persist_http_browser_media(
                            db, session_id, auth, m
                        ),
                    )
    except WebSocketDisconnect:
        pass
    finally:
        if socket is not None:
            hub.disconnect(session_id, socket)
