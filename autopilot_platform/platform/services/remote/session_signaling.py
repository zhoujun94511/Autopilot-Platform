"""设备远控会话信令、媒体帧、命令中继与 WebSocket 回退队列。"""

from __future__ import annotations

from typing import Any

from sqlalchemy.orm import Session

from autopilot_platform.core.schemas import (
    DeviceRemoteCommandIn,
    DeviceRemoteCommandStatusOut,
    MediaMessageIn,
    MediaPollOut,
    SignalingMessageIn,
    SignalingPollOut,
)
from autopilot_platform.runner.remote.shared.frame_bus import (
    binary_frame_to_http_payload,
)

from ...auth import AuthContext
from ...core.models import (
    DeviceRemoteSessionRow,
    db_get,
    new_id,
)
from .hub import get_remote_socket_hub
from .session_participants import (
    _ACTIVE,
    _active_participant_ids,
    _assert_session_access,
    _dequeue,
    _enqueue,
    _load_session_for_signaling_update,
    _participant_for_user,
    _signaling_load,
    _signaling_lock,
    _signaling_save,
    participant_role,
)

_BROWSER_WS_CHANNELS = frozenset({"signaling", "media", "command"})
_BROWSER_SIGNALING_TYPES = frozenset({"offer", "ice", "participant.left"})
# 旁观可发的只读命令：画面外的设备信息/文件列举/关键帧请求等，不含触控与写操作
_VIEWER_READONLY_COMMANDS = frozenset(
    {
        "device.info",
        "file.list",
        "file.stat",
        "file.pull",
        "app.list",
        "clipboard.get",
        "stream.stats",
        "stream.keyframe",
    }
)
_MEDIA_FRAME_SLOT = "media_frame_slot"
_MEDIA_FRAME_SEQ = "media_frame_seq"
_MEDIA_FRAME_ACK = "media_frame_ack"


def viewer_may_issue_command(name: str) -> bool:
    return (name or "").strip() in _VIEWER_READONLY_COMMANDS


# 信封「消息种类」：Runner 的 normalize_reliable_command 只在 type 是可靠命令名时才把它当命令，
# 普通 request/event 等种类不是命令名，不能参与观察者白名单判定。
_ENVELOPE_KINDS = frozenset(
    {"request", "result", "progress", "error", "event", "ping", "pong", "response", "reply"}
)


def command_names_from_envelope(message: dict[str, Any] | None) -> set[str]:
    """信封 name / type / t 与 payload.t / payload.name 一并取出，避免只读名夹带写操作。

    ``type`` 为 ``request`` 等消息种类时不是命令名，忽略；``type`` 若是别的值（例如
    ``input.tap``），Runner 会把它当命令名，必须参与判定。
    """
    data = message if isinstance(message, dict) else {}
    names: set[str] = set()
    for key in ("name", "type", "t"):
        top = data.get(key)
        top = top.strip() if isinstance(top, str) else ""
        if not top:
            continue
        if key == "type" and top.lower() in _ENVELOPE_KINDS:
            continue
        names.add(top)
    payload = data.get("payload")
    if isinstance(payload, dict):
        for key in ("t", "name"):
            nested = payload.get(key)
            nested = nested.strip() if isinstance(nested, str) else ""
            if nested:
                names.add(nested)
    return names


def command_name_from_envelope(message: dict[str, Any] | None) -> str:
    data = message if isinstance(message, dict) else {}
    payload = data.get("payload")
    if isinstance(payload, dict):
        nested = str(payload.get("t") or payload.get("name") or "").strip()
        if nested:
            return nested
    return str(data.get("name") or "").strip()


def canonicalize_viewer_envelope(message: dict[str, Any]) -> bool:
    """Collapse viewer command names to one canonical name (in place).

    Returns False if the envelope is not a single-name read-only command.
    """
    names = command_names_from_envelope(message)
    if len(names) != 1 or not viewer_may_issue_command(next(iter(names))):
        return False
    name = next(iter(names))
    message["name"] = name
    raw_type = message.get("type")
    if not (isinstance(raw_type, str) and raw_type.strip().lower() in _ENVELOPE_KINDS):
        message["type"] = name
    message.pop("t", None)
    payload = message.get("payload")
    if isinstance(payload, dict):
        payload["t"] = name
        payload.pop("name", None)
    return True


def viewer_may_issue_envelope(message: dict[str, Any] | None) -> bool:
    names = command_names_from_envelope(message)
    return bool(names) and all(viewer_may_issue_command(name) for name in names)


def flush_browser_signaling_queue(
    db: Session,
    session_id: str,
    *,
    participant_id: str = "",
) -> int:
    """Browser WS 刚上线时补发 DB 中积压的 answer/ice（对齐 Runner channels 双读）。"""
    if not get_remote_socket_hub().has_target(session_id, "browser"):
        return 0
    with _signaling_lock(session_id):
        row = _load_session_for_signaling_update(db, session_id)
        if row is None or row.status not in _ACTIVE:
            return 0
        msgs = _dequeue(row, for_role="browser", participant_id=participant_id)
        db.commit()
    sent = 0
    hub = get_remote_socket_hub()
    for payload in msgs:
        msg_type = str(payload.get("type") or "").strip().lower()
        if msg_type not in ("offer", "answer", "ice"):
            continue
        envelope: dict[str, Any] = {
            "channel": "signaling",
            "type": "event",
            "name": msg_type,
            "participant_id": str(payload.get("participant_id") or participant_id),
            "payload": payload,
        }
        if hub.publish(
            session_id,
            envelope,
            target_role="browser",
            participant_id=participant_id,
        ):
            sent += 1
    return sent


def post_signaling(
    db: Session, session_id: str, auth: AuthContext, body: SignalingMessageIn
) -> dict[str, str]:
    with _signaling_lock(session_id):
        row = _load_session_for_signaling_update(db, session_id)
        if row is None:
            raise LookupError("远控会话不存在")
        _assert_session_access(db, auth, row)
        if row.status not in _ACTIVE:
            raise PermissionError("远控会话已结束")

        role = (body.from_role or "browser").strip().lower()
        if auth.kind == "runner":
            role = "runner"
        elif auth.kind == "user":
            role = "browser"
        if role not in ("browser", "runner"):
            raise ValueError("from_role 须为 browser 或 runner")

        msg_type = (body.type or "").strip().lower()
        if msg_type not in ("offer", "answer", "ice"):
            raise ValueError("type 须为 offer | answer | ice")

        peer = "runner" if role == "browser" else "browser"
        pid = body.participant_id or ""
        live_role = body.participant_role or ""
        if role == "browser" and auth.kind == "user":
            participant = _participant_for_user(db, row.id, auth.user_id)
            pid = participant.id if participant is not None else ""
            live_role = participant.role if participant is not None else (
                participant_role(db, row, auth) or ""
            )
        payload: dict[str, Any] = {
            "type": msg_type,
            "from_role": role,
            "sdp": body.sdp or "",
            "candidate": body.candidate or {},
            "participant_id": pid,
            "participant_role": live_role,
        }
        hub = get_remote_socket_hub()
        envelope: dict[str, Any] = {
            "channel": "signaling",
            "type": "event",
            "name": msg_type,
            "participant_id": pid,
            "payload": payload,
        }
        if peer == "browser":
            # 浏览器常 WS 晚于 offer：answer/ice 必须入队供 poll 消费。
            _enqueue(row, for_role=peer, message=payload)
            hub.publish(
                session_id,
                envelope,
                target_role=peer,
                participant_id=pid,
            )
        elif hub.has_target(session_id, peer):
            # Runner 已 WS 在线：直推 envelope（Runner drain_signaling 消费），不写 DB。
            hub.publish(
                session_id,
                envelope,
                target_role=peer,
                participant_id=pid,
            )
        else:
            # Runner 离线 / 跨 worker：HTTP poll 兜底。
            _enqueue(row, for_role=peer, message=payload)
        db.commit()
    return {"ok": "true"}


def poll_signaling(
    db: Session, session_id: str, auth: AuthContext
) -> SignalingPollOut:
    with _signaling_lock(session_id):
        row = _load_session_for_signaling_update(db, session_id)
        if row is None:
            raise LookupError("远控会话不存在")
        _assert_session_access(db, auth, row)
        role = "runner" if auth.kind == "runner" else "browser"
        pid = ""
        if role == "browser" and auth.kind == "user":
            participant = _participant_for_user(db, row.id, auth.user_id)
            pid = participant.id if participant is not None else ""
        msgs = _dequeue(row, for_role=role, participant_id=pid)
        st = row.status
        db.commit()
    return SignalingPollOut(messages=msgs, session_status=st)


def _http_frame_slot_needed(db: Session, row: DeviceRemoteSessionRow) -> bool:
    """有人走 HTTP 拉 MJPEG 时才落库；全员 browser WS 在线则跳过，避免 15fps 写库。"""
    hub = get_remote_socket_hub()
    ws_ids = hub.connected_browser_participant_ids(row.id)
    if not ws_ids:
        return True
    cached = hub.get_cached_active_pids(row.id)
    if cached is not None:
        active = set(cached)
    else:
        ver = hub.session_version(row.id)
        active = _active_participant_ids(db, row.id)
        hub.set_cached_active_pids(
            row.id, frozenset(active), expected_version=ver
        )
    if not active:
        return True
    return not active.issubset(ws_ids)


def _media_enqueue(
    row: DeviceRemoteSessionRow, *, for_role: str, message: dict[str, Any]
) -> None:
    """media 与 SDP 分离。

    browser 的 JPEG **只存最新一帧**（不按旁观人数复制），用 per-consumer seq
    游标 fan-out；input/command 仍走消费即删队列（Runner 只有一路）。
    """
    data = _signaling_load(row)
    key = f"media_to_{for_role}"
    queued_type = str(message.get("type") or "")
    if queued_type == "frame" and for_role == "browser":
        seq = int(data.get(_MEDIA_FRAME_SEQ) or 0) + 1
        data[_MEDIA_FRAME_SEQ] = seq
        data[_MEDIA_FRAME_SLOT] = message
        leftover = [
            item
            for item in list(data.get(key) or [])
            if str(item.get("type") or "") != "frame"
        ]
        data[key] = leftover
        _signaling_save(row, data)
        return
    queue = list(data.get(key) or [])
    queue.append(message)
    data[key] = queue[-30:]
    _signaling_save(row, data)


def _media_dequeue(
    row: DeviceRemoteSessionRow,
    *,
    for_role: str,
    consumer_id: str = "",
) -> list[dict[str, Any]]:
    data = _signaling_load(row)
    key = f"media_to_{for_role}"
    queued = list(data.get(key) or [])
    if for_role != "browser":
        data[key] = []
        _signaling_save(row, data)
        return queued

    frames = [item for item in queued if str(item.get("type") or "") == "frame"]
    events = [item for item in queued if str(item.get("type") or "") != "frame"]
    data[key] = []
    if frames and not isinstance(data.get(_MEDIA_FRAME_SLOT), dict):
        data[_MEDIA_FRAME_SLOT] = frames[-1]
        data[_MEDIA_FRAME_SEQ] = max(1, int(data.get(_MEDIA_FRAME_SEQ) or 0))

    out: list[dict[str, Any]] = list(events)
    cid = (consumer_id or "").strip() or "browser"
    slot = data.get(_MEDIA_FRAME_SLOT)
    frame_seq = int(data.get(_MEDIA_FRAME_SEQ) or 0)
    acks = dict(data.get(_MEDIA_FRAME_ACK) or {})
    last = int(acks.get(cid) or 0)
    if isinstance(slot, dict) and frame_seq > last:
        out.append(slot)
        acks[cid] = frame_seq
        if len(acks) > 24:
            ranked = sorted(acks.items(), key=lambda item: item[1], reverse=True)
            acks = dict(ranked[:24])
            acks[cid] = frame_seq
        data[_MEDIA_FRAME_ACK] = acks
    _signaling_save(row, data)
    return out


def _command_statuses(row: DeviceRemoteSessionRow) -> dict[str, dict[str, Any]]:
    data = _signaling_load(row)
    raw = data.get("command_statuses")
    return dict(raw) if isinstance(raw, dict) else {}


def _save_command_status(
    row: DeviceRemoteSessionRow,
    request_id: str,
    status: dict[str, Any],
) -> None:
    data = _signaling_load(row)
    statuses = _command_statuses(row)
    statuses[request_id] = status
    data["command_statuses"] = dict(list(statuses.items())[-100:])
    _signaling_save(row, data)


def _build_command_status_from_reply(
    reply_payload: dict[str, Any],
    *,
    existing: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    request_id = str(reply_payload.get("request_id") or "").strip()
    if not request_id:
        return None
    reply_type = str(reply_payload.get("t") or "")
    is_error = (
        reply_type == "error"
        or reply_type.endswith(".error")
        or (
            reply_payload.get("ok") is False
            and bool(reply_payload.get("error") or reply_payload.get("error_code"))
        )
    )
    is_progress = (
        reply_type.endswith(".progress")
        or reply_type.endswith(".ready")
        or reply_type.endswith(".chunk")
    )
    result_payload = dict(reply_payload)
    if reply_type.endswith(".chunk"):
        result_payload.pop("data", None)
    prev_name = str((existing or {}).get("name") or "")
    return {
        "request_id": request_id,
        "name": str(reply_payload.get("for") or prev_name),
        "status": (
            "failed"
            if is_error
            else "running"
            if is_progress
            else "completed"
        ),
        "progress": float(reply_payload.get("progress") or 0),
        "result": result_payload,
        "error_code": str(reply_payload.get("error_code") or ""),
        "error_message": str(reply_payload.get("error") or ""),
    }


def _extract_command_reply_payload(
    message: dict[str, Any],
) -> dict[str, Any] | None:
    if not isinstance(message, dict):
        return None
    channel = str(message.get("channel") or "").strip()
    top_name = str(message.get("name") or "").strip()
    top_type = str(message.get("type") or "").strip()
    raw_outer = message.get("payload")
    outer_payload: dict[str, Any] = (
        dict(raw_outer) if isinstance(raw_outer, dict) else {}
    )
    outer_type = str(outer_payload.get("type") or "").strip()

    reply_body: dict[str, Any] | None = None
    if top_name == "command_reply" or top_type == "command_reply" or outer_type == "command_reply":
        nested = outer_payload.get("payload")
        reply_body = dict(nested) if isinstance(nested, dict) else dict(outer_payload)
    elif channel == "command" and top_type in ("result", "error", "progress"):
        nested = outer_payload.get("payload")
        if outer_type == "command_reply" and isinstance(nested, dict):
            reply_body = dict(nested)
        else:
            reply_body = dict(outer_payload)
    if reply_body is None:
        return None

    request_id = str(
        reply_body.get("request_id")
        or outer_payload.get("request_id")
        or message.get("request_id")
        or ""
    ).strip()
    if not request_id:
        return None
    reply_body["request_id"] = request_id
    return reply_body


def is_ws_command_reply(message: dict[str, Any]) -> bool:
    return _extract_command_reply_payload(message) is not None


def persist_ws_command_reply(
    db: Session,
    session_id: str,
    auth: AuthContext,
    message: dict[str, Any],
) -> bool:
    """Runner 经 WS 直推 command_reply 时同步持久化命令状态，确保 GET /commands/{id} 可收敛。"""
    reply_body = _extract_command_reply_payload(message)
    if reply_body is None:
        return False
    reply_type = str(reply_body.get("t") or "")
    is_chunk_only = reply_type.endswith(".chunk") and not reply_body.get("progress")
    with _signaling_lock(session_id):
        row = _load_session_for_signaling_update(db, session_id)
        if row is None:
            return False
        _assert_session_access(db, auth, row)
        existing = _command_statuses(row).get(str(reply_body["request_id"]))
        if is_chunk_only and existing is not None and existing.get("status") == "running":
            return False
        status = _build_command_status_from_reply(reply_body, existing=existing)
        if status is None:
            return False
        _save_command_status(row, status["request_id"], status)
        db.commit()
    return True


def post_command(
    db: Session,
    session_id: str,
    auth: AuthContext,
    body: DeviceRemoteCommandIn,
) -> DeviceRemoteCommandStatusOut:
    with _signaling_lock(session_id):
        row = _load_session_for_signaling_update(db, session_id)
        if row is None:
            raise LookupError("远控会话不存在")
        _assert_session_access(db, auth, row)
        if participant_role(db, row, auth) != "controller":
            if not viewer_may_issue_command(body.name):
                raise PermissionError("旁观者为只读，不能执行命令")
        if row.status not in _ACTIVE:
            raise PermissionError("远控会话已结束")
        request_id = (body.request_id or new_id())[:128]
        event = {
            "t": body.name,
            "name": body.name,
            "request_id": request_id,
            **dict(body.payload or {}),
        }
        envelope = {
            "channel": "command",
            "type": "request",
            "name": body.name,
            "request_id": request_id,
            "participant_id": "",
            "payload": event,
        }
        if not get_remote_socket_hub().publish(
            session_id, envelope, target_role="runner"
        ):
            _media_enqueue(row, for_role="runner", message=event)
        status = {
            "request_id": request_id,
            "name": body.name,
            "status": "accepted",
            "progress": 0,
            "result": {},
            "error_code": "",
            "error_message": "",
        }
        _save_command_status(row, request_id, status)
        db.commit()
    return DeviceRemoteCommandStatusOut(**status)


def get_command_status(
    db: Session,
    session_id: str,
    request_id: str,
    auth: AuthContext,
) -> DeviceRemoteCommandStatusOut:
    row = db_get(db, DeviceRemoteSessionRow, session_id)
    if row is None:
        raise LookupError("远控会话不存在")
    _assert_session_access(db, auth, row)
    status = _command_statuses(row).get(request_id)
    if status is None:
        raise LookupError("远控命令不存在")
    return DeviceRemoteCommandStatusOut(**status)


def post_media(
    db: Session, session_id: str, auth: AuthContext, body: MediaMessageIn
) -> dict[str, str]:
    with _signaling_lock(session_id):
        row = _load_session_for_signaling_update(db, session_id)
        if row is None:
            raise LookupError("远控会话不存在")
        _assert_session_access(db, auth, row)
        if row.status not in _ACTIVE:
            raise PermissionError("远控会话已结束")

        role = (body.from_role or "browser").strip().lower()
        if auth.kind == "runner":
            role = "runner"
        elif auth.kind == "user":
            role = "browser"
        if role not in ("browser", "runner"):
            raise ValueError("from_role 须为 browser 或 runner")

        msg_type = (body.type or "").strip().lower()
        if msg_type not in ("frame", "input", "command", "command_reply"):
            raise ValueError("type 须为 frame | input | command | command_reply")
        if msg_type == "frame" and role != "runner":
            raise ValueError("仅 Runner 可推送 frame")
        if msg_type == "input" and role != "browser":
            raise ValueError("仅浏览器可推送 input")
        live_role = participant_role(db, row, auth)
        if role == "browser" and msg_type == "input" and live_role != "controller":
            raise PermissionError("旁观者为只读，不能控制设备")
        if role == "browser" and msg_type == "command" and live_role != "controller":
            payload = body.payload if isinstance(body.payload, dict) else {}
            cmd = str(payload.get("t") or payload.get("name") or "").strip()
            if not viewer_may_issue_command(cmd):
                raise PermissionError("旁观者为只读，不能控制设备")
        if msg_type == "frame" and not (body.data_b64 or "").strip():
            raise ValueError("frame 缺少 data_b64")

        peer = "browser" if role == "runner" else "runner"
        payload = {
            "type": msg_type,
            "from_role": role,
            "mime": body.mime or "image/jpeg",
            "data_b64": body.data_b64 or "",
            "width": int(body.width or 0),
            "height": int(body.height or 0),
            "ts": float(body.ts or 0),
            "payload": body.payload if body.payload is not None else {},
        }
        # 粗限：单帧 base64 过大直接拒（约 2.5MB 原始）
        if msg_type == "frame" and len(payload["data_b64"]) > 3_500_000:
            raise ValueError("frame 过大")
        if msg_type == "command_reply" and isinstance(body.payload, dict):
            request_id = str(body.payload.get("request_id") or "").strip()
            if request_id:
                existing = _command_statuses(row).get(request_id)
                status = _build_command_status_from_reply(
                    body.payload, existing=existing
                )
                if status is not None:
                    _save_command_status(row, request_id, status)
        ws_payload = {
            "channel": "media" if msg_type in ("frame", "input") else "command",
            "type": "event" if msg_type in ("frame", "input") else "result",
            "name": msg_type,
            "request_id": str(
                payload.get("payload", {}).get("request_id", "")
                if isinstance(payload.get("payload"), dict)
                else ""
            ),
            "payload": payload,
        }
        published = get_remote_socket_hub().publish(
            session_id,
            ws_payload,
            target_role=peer,
        )
        persist_http_frame = (
            peer == "browser"
            and msg_type == "frame"
            and _http_frame_slot_needed(db, row)
        )
        if persist_http_frame or not published:
            _media_enqueue(row, for_role=peer, message=payload)
        if persist_http_frame or not published or msg_type == "command_reply":
            db.commit()
    return {"ok": "true"}


def poll_media(db: Session, session_id: str, auth: AuthContext) -> MediaPollOut:
    with _signaling_lock(session_id):
        row = _load_session_for_signaling_update(db, session_id)
        if row is None:
            raise LookupError("远控会话不存在")
        _assert_session_access(db, auth, row)
        role = "runner" if auth.kind == "runner" else "browser"
        consumer_id = ""
        if role == "browser" and auth.kind == "user":
            participant = _participant_for_user(db, row.id, auth.user_id)
            consumer_id = (
                participant.id if participant is not None else f"user:{auth.user_id}"
            )
        msgs = _media_dequeue(row, for_role=role, consumer_id=consumer_id)
        st = row.status
        db.commit()
    return MediaPollOut(messages=msgs, session_status=st)


def enqueue_ws_fallback(
    db: Session,
    session_id: str,
    auth: AuthContext,
    message: dict[str, Any],
    *,
    target_role: str,
) -> None:
    """WebSocket 对端离线时将 envelope 投递到旧 HTTP 队列。"""
    if target_role not in ("browser", "runner"):
        raise ValueError("非法 target_role")
    with _signaling_lock(session_id):
        row = _load_session_for_signaling_update(db, session_id)
        if row is None:
            raise LookupError("远控会话不存在")
        _assert_session_access(db, auth, row)
        if row.status not in _ACTIVE:
            raise PermissionError("远控会话已结束")
        channel = str(message.get("channel") or "").strip()
        if target_role == "runner":
            if channel not in _BROWSER_WS_CHANNELS:
                raise ValueError("不支持的远控通道")
            live_role = participant_role(db, row, auth)
            if channel == "signaling":
                raw_payload = message.get("payload")
                payload = dict(raw_payload) if isinstance(raw_payload, dict) else {}
                payload.pop("t", None)
                top_name = str(message.get("name") or "").strip().lower()
                payload_type = str(payload.get("type") or "").strip().lower()
                sig_type = payload_type or top_name
                if (
                    (top_name and top_name not in _BROWSER_SIGNALING_TYPES)
                    or (payload_type and payload_type not in _BROWSER_SIGNALING_TYPES)
                    or sig_type not in _BROWSER_SIGNALING_TYPES
                ):
                    raise ValueError("非法信令消息类型")
                payload["type"] = sig_type
                if auth.kind == "user":
                    part = _participant_for_user(db, row.id, auth.user_id)
                    payload["participant_id"] = part.id if part is not None else ""
                    payload["participant_role"] = live_role
                else:
                    payload.setdefault(
                        "participant_id", message.get("participant_id") or ""
                    )
                    payload.setdefault(
                        "participant_role", message.get("participant_role") or ""
                    )
                _enqueue(row, for_role=target_role, message=payload)
                db.commit()
                return
            if channel == "media":
                if live_role != "controller":
                    raise PermissionError("旁观者为只读，不能控制设备")
            elif channel == "command":
                if live_role != "controller" and not (
                    viewer_may_issue_envelope(message)
                    and canonicalize_viewer_envelope(message)
                ):
                    raise PermissionError("旁观者为只读，不能控制设备")
        if channel == "signaling":
            payload = dict(message.get("payload") or message)
            payload.pop("t", None)
            payload.setdefault("participant_id", message.get("participant_id") or "")
            payload.setdefault(
                "participant_role", message.get("participant_role") or ""
            )
            _enqueue(row, for_role=target_role, message=payload)
        else:
            if target_role == "browser":
                reply_body = _extract_command_reply_payload(message)
                if reply_body is not None:
                    existing = _command_statuses(row).get(
                        str(reply_body["request_id"])
                    )
                    cmd_status = _build_command_status_from_reply(
                        reply_body, existing=existing
                    )
                    if cmd_status is not None:
                        _save_command_status(
                            row, cmd_status["request_id"], cmd_status
                        )
            payload = message.get("payload")
            queued = dict(payload) if isinstance(payload, dict) else dict(message)
            _media_enqueue(row, for_role=target_role, message=queued)
        db.commit()


def maybe_persist_http_browser_media(
    db: Session,
    session_id: str,
    auth: AuthContext,
    message: dict[str, Any],
) -> None:
    """Runner WS 已 fan-out 时，给仍走 HTTP 的旁观补最新一帧（不复制多份 JPEG）。"""
    payload = message.get("payload")
    queued = dict(payload) if isinstance(payload, dict) else dict(message)
    if str(queued.get("type") or message.get("name") or "") != "frame":
        return
    queued.setdefault("type", "frame")
    with _signaling_lock(session_id):
        row = _load_session_for_signaling_update(db, session_id)
        if row is None or row.status not in _ACTIVE:
            return
        _assert_session_access(db, auth, row)
        if not _http_frame_slot_needed(db, row):
            return
        _media_enqueue(row, for_role="browser", message=queued)
        db.commit()


def enqueue_ws_binary_frame_fallback(
    db: Session,
    session_id: str,
    auth: AuthContext,
    packed: bytes,
) -> None:
    """Runner 二进制画面在无 browser WS 时落入 HTTP 单槽。"""
    queued = binary_frame_to_http_payload(packed)
    if queued is None:
        return
    with _signaling_lock(session_id):
        row = _load_session_for_signaling_update(db, session_id)
        if row is None:
            raise LookupError("远控会话不存在")
        _assert_session_access(db, auth, row)
        _media_enqueue(row, for_role="browser", message=queued)
        db.commit()


def maybe_persist_http_browser_binary_frame(
    db: Session,
    session_id: str,
    auth: AuthContext,
    packed: bytes,
) -> None:
    queued = binary_frame_to_http_payload(packed)
    if queued is None:
        return
    with _signaling_lock(session_id):
        row = _load_session_for_signaling_update(db, session_id)
        if row is None or row.status not in _ACTIVE:
            return
        _assert_session_access(db, auth, row)
        if not _http_frame_slot_needed(db, row):
            return
        _media_enqueue(row, for_role="browser", message=queued)
        db.commit()
