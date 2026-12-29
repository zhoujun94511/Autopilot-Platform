"""Multi-device group control broadcast for active remote sessions."""

from __future__ import annotations

import math
from typing import Any

from sqlalchemy.orm import Session

from ...auth import AuthContext
from ...core.models import DeviceRemoteSessionRow, new_id
from .hub import get_remote_socket_hub
from .session_audit import record_remote_action
from .session_participants import (
    _ACTIVE,
    _load_session_for_signaling_update,
    _signaling_lock,
    participant_role,
)
from .session_signaling import _media_enqueue, _save_command_status

MAX_GROUP_TARGETS = 20
ALLOWED_GROUP_ACTIONS = frozenset(
    {
        "input.tap",
        "input.swipe",
        "input.key",
        "input.text",
        "input.home",
        "input.back",
    }
)
_RESERVED_PARAM_KEYS = frozenset(
    {
        "action",
        "cmd",
        "type",
        "command_id",
        "t",
        "name",
        "request_id",
        "channel",
        "participant_id",
        "payload",
        "from_role",
    }
)
_ANDROID_KEYCODE_HOME = 3
_ANDROID_KEYCODE_BACK = 4


def _has_controller_permission(
    db: Session,
    row: DeviceRemoteSessionRow,
    auth: AuthContext,
) -> bool:
    if auth.kind != "user" or not auth.user_id:
        return False
    return participant_role(db, row, auth) == "controller"


def _deduplicate_session_ids(session_ids: list[str]) -> list[str]:
    seen: set[str] = set()
    unique: list[str] = []
    for raw_sid in session_ids:
        sid = (raw_sid or "").strip()
        if not sid or sid in seen:
            continue
        seen.add(sid)
        unique.append(sid)
    return unique


def _sanitize_params(params: dict[str, Any] | None) -> dict[str, Any]:
    if not isinstance(params, dict):
        return {}
    return {k: v for k, v in params.items() if k not in _RESERVED_PARAM_KEYS}


def _require_number(params: dict[str, Any], *keys: str) -> float:
    for key in keys:
        val = params.get(key)
        if val is not None and val != "" and not isinstance(val, bool):
            try:
                num = float(val)
            except (TypeError, ValueError, OverflowError) as exc:
                raise ValueError(f"参数 {key} 必须为数字") from exc
            if not math.isfinite(num):
                raise ValueError("参数值无效")
            return num
    raise ValueError(f"缺少必要参数: {keys[0]}")


def _require_int(params: dict[str, Any], *keys: str) -> int:
    for key in keys:
        val = params.get(key)
        if val is not None and val != "" and not isinstance(val, bool):
            try:
                return int(val)
            except (TypeError, ValueError, OverflowError) as exc:
                raise ValueError(f"参数 {key} 必须为整数") from exc
    raise ValueError(f"缺少必要参数: {keys[0]}")


def _optional_int(params: dict[str, Any], key: str, default: int) -> int:
    val = params.get(key)
    if val is None or val == "":
        return default
    if isinstance(val, bool):
        raise ValueError("参数值无效")
    try:
        return int(val)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError("参数值无效") from exc


def _wrap_media_input(payload: dict[str, Any], request_id: str) -> dict[str, Any]:
    return {
        "type": "input",
        "from_role": "browser",
        "request_id": request_id,
        "payload": payload,
    }


def _build_runner_messages(
    *,
    platform: str,
    action: str,
    params: dict[str, Any],
    request_id: str,
) -> tuple[str, list[dict[str, Any]], str]:
    """Translate group action into exact Android/iOS runner protocol messages."""
    plat = (platform or "").strip().lower()
    if plat == "android":
        if action == "input.tap":
            x = _require_number(params, "x")
            y = _require_number(params, "y")
            batch = [
                {"t": "touch", "x": x, "y": y, "action": 0},
                {"t": "touch", "x": x, "y": y, "action": 1},
            ]
            return "media", [_wrap_media_input({"batch": batch}, request_id)], "input"
        if action == "input.swipe":
            sx = _require_number(params, "startX", "x1")
            sy = _require_number(params, "startY", "y1")
            ex = _require_number(params, "endX", "x2")
            ey = _require_number(params, "endY", "y2")
            dur = _optional_int(params, "duration", 200)
            payload = {
                "t": "swipe",
                "startX": sx,
                "startY": sy,
                "endX": ex,
                "endY": ey,
                "duration": dur,
            }
            return "media", [_wrap_media_input(payload, request_id)], "input"
        if action == "input.key":
            code = _require_int(params, "code", "keycode")
            batch = [
                {"t": "key", "code": code, "action": 0},
                {"t": "key", "code": code, "action": 1},
            ]
            return "media", [_wrap_media_input({"batch": batch}, request_id)], "input"
        if action == "input.text":
            text = str(params.get("text") or "")
            return "media", [_wrap_media_input({"t": "text", "text": text}, request_id)], "input"
        if action == "input.home":
            batch = [
                {"t": "key", "code": _ANDROID_KEYCODE_HOME, "action": 0},
                {"t": "key", "code": _ANDROID_KEYCODE_HOME, "action": 1},
            ]
            return "media", [_wrap_media_input({"batch": batch}, request_id)], "input"
        if action == "input.back":
            batch = [
                {"t": "key", "code": _ANDROID_KEYCODE_BACK, "action": 0},
                {"t": "key", "code": _ANDROID_KEYCODE_BACK, "action": 1},
            ]
            return "media", [_wrap_media_input({"batch": batch}, request_id)], "input"
        raise ValueError(f"Android 远控不支持群控动作: {action}")

    if plat == "ios":
        if action == "input.tap":
            x = _require_number(params, "x")
            y = _require_number(params, "y")
            return (
                "media",
                [
                    _wrap_media_input({"t": "touch", "x": x, "y": y, "action": 0}, request_id),
                    _wrap_media_input({"t": "touch", "x": x, "y": y, "action": 1}, request_id),
                ],
                "input",
            )
        if action == "input.swipe":
            sx = _require_number(params, "startX", "x1")
            sy = _require_number(params, "startY", "y1")
            ex = _require_number(params, "endX", "x2")
            ey = _require_number(params, "endY", "y2")
            dur = _optional_int(params, "duration", 300)
            payload = {
                "t": "swipe",
                "startX": sx,
                "startY": sy,
                "endX": ex,
                "endY": ey,
                "duration": dur,
            }
            return "media", [_wrap_media_input(payload, request_id)], "input"
        if action == "input.text":
            text = str(params.get("text") or "")
            event = {
                "t": "input.text",
                "name": "input.text",
                "request_id": request_id,
                "text": text,
            }
            return "command", [event], "input.text"
        if action == "input.key":
            key = str(params.get("key") or "").strip()
            if not key:
                raise ValueError("iOS input.key 缺少必要参数: key")
            event = {
                "t": "input.key",
                "name": "input.key",
                "request_id": request_id,
                "key": key,
            }
            return "command", [event], "input.key"
        if action == "input.home":
            event = {
                "t": "home",
                "name": "home",
                "request_id": request_id,
            }
            return "command", [event], "home"
        if action == "input.back":
            raise ValueError("iOS 远控不支持 input.back")
        raise ValueError(f"iOS 远控不支持群控动作: {action}")

    raise ValueError(f"不支持的远控平台: {plat or 'unknown'}")


def _dispatch_input_command(
    db: Session,
    row: DeviceRemoteSessionRow,
    *,
    action: str,
    params: dict[str, Any],
) -> str:
    request_id = new_id()[:128]
    channel, messages, command_name = _build_runner_messages(
        platform=str(row.platform or ""),
        action=action,
        params=params,
        request_id=request_id,
    )
    hub = get_remote_socket_hub()
    msg_type = "event" if channel == "media" else "request"
    for message in messages:
        envelope: dict[str, Any] = {
            "channel": channel,
            "type": msg_type,
            "name": command_name,
            "request_id": request_id,
            "participant_id": "",
            "payload": message,
        }
        if not hub.publish(row.id, envelope, target_role="runner"):
            _media_enqueue(row, for_role="runner", message=message)
    status_payload: dict[str, Any] = {
        "request_id": request_id,
        "name": action,
        "status": "accepted",
        "progress": 0,
        "result": {},
        "error_code": "",
        "error_message": "",
    }
    _save_command_status(row, request_id, status_payload)
    db.commit()
    return request_id


def broadcast_group_input(
    db: Session,
    *,
    session_ids: list[str],
    action: str,
    params: dict[str, Any],
    auth: AuthContext,
    sensitive: bool = False,
) -> dict[str, Any]:
    """Broadcast a remote input command to multiple controlled active sessions."""
    clean_action = (action or "").strip()
    if clean_action not in ALLOWED_GROUP_ACTIONS:
        raise ValueError(f"不支持的群控输入动作: {clean_action}")

    unique_ids = _deduplicate_session_ids(session_ids)
    if not unique_ids:
        raise ValueError("session_ids 不能为空")
    if len(unique_ids) > MAX_GROUP_TARGETS:
        raise ValueError(f"单次群控最多支持 {MAX_GROUP_TARGETS} 个会话")

    clean_params = _sanitize_params(params)
    actor = auth.username or auth.user_id or auth.kind
    is_sensitive = bool(sensitive) or clean_action == "input.text"

    succeeded: list[str] = []
    failed: list[dict[str, str]] = []

    for sid in unique_ids:
        with _signaling_lock(sid):
            row = _load_session_for_signaling_update(db, sid)
            if row is None:
                failed.append({"session_id": sid, "error": "远控会话不存在"})
                continue
            if row.status not in _ACTIVE:
                failed.append({"session_id": sid, "error": "远控会话已结束"})
                continue
            if not _has_controller_permission(db, row, auth):
                failed.append({"session_id": sid, "error": "无权控制该远控会话"})
                continue

            try:
                request_id = _dispatch_input_command(
                    db,
                    row,
                    action=clean_action,
                    params=clean_params,
                )
            except ValueError as exc:
                failed.append({"session_id": sid, "error": str(exc)})
                continue

        audit_payload = {"request_id": request_id, **clean_params}
        record_remote_action(
            sid,
            actor=actor,
            action=clean_action,
            payload=audit_payload,
            sensitive=is_sensitive,
        )
        succeeded.append(sid)

    return {
        "total": len(unique_ids),
        "succeeded": succeeded,
        "failed": failed,
    }
