"""设备远控会话：创建 / 生命周期 / Runner 拉令 / 设备日志控制。

与 reservation 解耦：关闭远控 ≠ 释放占用；释放占用时应关闭远控。
参与者管理与信令/媒体/命令中继已拆分至 ``session_participants`` 与
``session_signaling``，并在此模块全量重导出以保持 100% 向后兼容。
"""

from __future__ import annotations

import json
import os
import re
from datetime import timedelta
from typing import Any

from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from autopilot_platform.core.schemas import (
    DeviceRemoteCommandOut,
    DeviceRemotePrewarmHintOut,
    DeviceRemoteSessionCreate,
    DeviceRemoteSessionOut,
)

from ...auth import AuthContext
from ...core import api_messages as msg
from ...core.models import (
    DeviceRemoteSessionRow,
    DeviceReservationRow,
    DeviceRow,
    UserRow,
    db_get,
    new_id,
    utcnow,
)
from ...core.security import create_device_log_stream_token
from ...core.settings import stream_token_minutes
from ...tenancy.projects import is_platform_admin
from . import device_log_bus
from .hub import get_remote_socket_hub
from .policy import can_user_use_device
from .session_participants import (
    _ACTIVE as _ACTIVE,
    _PARTICIPANT_ACTIVE as _PARTICIPANT_ACTIVE,
    _SIGNALING_LOCKS as _SIGNALING_LOCKS,
    _SIGNALING_LOCKS_GUARD as _SIGNALING_LOCKS_GUARD,
    _active_participant_ids as _active_participant_ids,
    _assert_session_access as _assert_session_access,
    _close_participants as _close_participants,
    _dequeue as _dequeue,
    _enqueue as _enqueue,
    _ensure_controller_participant as _ensure_controller_participant,
    _has_other_active_controller as _has_other_active_controller,
    _ice_servers as _ice_servers,
    _latest_participant_for_user as _latest_participant_for_user,
    _load_session_for_signaling_update as _load_session_for_signaling_update,
    _participant_for_user as _participant_for_user,
    _participant_out as _participant_out,
    _publish_peer_control as _publish_peer_control,
    _resolve_user_participant_role as _resolve_user_participant_role,
    _session_out as _session_out,
    _signaling_load as _signaling_load,
    _signaling_lock as _signaling_lock,
    _signaling_save as _signaling_save,
    can_manage_remote_session as can_manage_remote_session,
    join_device_remote_session as join_device_remote_session,
    join_remote_session as join_remote_session,
    leave_remote_participant as leave_remote_participant,
    list_remote_participants as list_remote_participants,
    participant_role as participant_role,
    promote_remote_participant as promote_remote_participant,
)
from .session_signaling import (
    _BROWSER_SIGNALING_TYPES as _BROWSER_SIGNALING_TYPES,
    _BROWSER_WS_CHANNELS as _BROWSER_WS_CHANNELS,
    _MEDIA_FRAME_ACK as _MEDIA_FRAME_ACK,
    _MEDIA_FRAME_SEQ as _MEDIA_FRAME_SEQ,
    _MEDIA_FRAME_SLOT as _MEDIA_FRAME_SLOT,
    _VIEWER_READONLY_COMMANDS as _VIEWER_READONLY_COMMANDS,
    _build_command_status_from_reply as _build_command_status_from_reply,
    _command_statuses as _command_statuses,
    _extract_command_reply_payload as _extract_command_reply_payload,
    _http_frame_slot_needed as _http_frame_slot_needed,
    _media_dequeue as _media_dequeue,
    _media_enqueue as _media_enqueue,
    _save_command_status as _save_command_status,
    command_name_from_envelope as command_name_from_envelope,
    command_names_from_envelope as command_names_from_envelope,
    enqueue_ws_binary_frame_fallback as enqueue_ws_binary_frame_fallback,
    enqueue_ws_fallback as enqueue_ws_fallback,
    flush_browser_signaling_queue as flush_browser_signaling_queue,
    get_command_status as get_command_status,
    is_ws_command_reply as is_ws_command_reply,
    maybe_persist_http_browser_binary_frame as maybe_persist_http_browser_binary_frame,
    maybe_persist_http_browser_media as maybe_persist_http_browser_media,
    persist_ws_command_reply as persist_ws_command_reply,
    poll_media as poll_media,
    poll_signaling as poll_signaling,
    post_command as post_command,
    post_media as post_media,
    post_signaling as post_signaling,
    canonicalize_viewer_envelope as canonicalize_viewer_envelope,
    viewer_may_issue_command as viewer_may_issue_command,
    viewer_may_issue_envelope as viewer_may_issue_envelope,
)

_ANDROID_CAPS = ["mirror", "control", "webrtc", "android-scrcpy"]
_IOS_CAPS = ["mirror", "control", "mjpeg", "ios-wda"]
_SAFE_LOG_TAG_RE = re.compile(r"^[A-Za-z0-9._/-]{1,64}$")


def max_remote_sessions_per_runner() -> int:
    """0 表示 Platform 不限制；默认 4 与 Runner AUTOPILOT_MAX_CONCURRENT_REMOTE 对齐。"""
    try:
        return max(0, min(32, int(os.getenv("MC_MAX_REMOTE_SESSIONS_PER_RUNNER", "4"))))
    except (TypeError, ValueError):
        return 4


def _count_active_remote_for_runner(db: Session, runner_id: str) -> int:
    rid = (runner_id or "").strip()
    if not rid:
        return 0
    return int(
        db.scalar(
            select(func.count())
            .select_from(DeviceRemoteSessionRow)
            .where(
                DeviceRemoteSessionRow.runner_id == rid,
                DeviceRemoteSessionRow.status.in_(tuple(_ACTIVE)),
            )
        )
        or 0
    )


def _caps_for_platform(platform: str) -> list[str]:
    p = (platform or "").strip().lower()
    if p == "ios":
        return list(_IOS_CAPS)
    if p == "android":
        return list(_ANDROID_CAPS)
    return ["mirror", "control"]


def expire_remote_sessions(db: Session) -> int:
    now = utcnow()
    rows = list(
        db.scalars(
            select(DeviceRemoteSessionRow).where(
                DeviceRemoteSessionRow.status.in_(tuple(_ACTIVE)),
                DeviceRemoteSessionRow.expires_at.is_not(None),
                DeviceRemoteSessionRow.expires_at <= now,
            )
        ).all()
    )
    if not rows:
        return 0
    expired_ids: list[str] = []
    for row in rows:
        row.status = "closed"
        row.closed_at = now
        row.error_message = row.error_message or "expired"
        _close_participants(db, row, now)
        device_log_bus.drop(row.id)
        expired_ids.append(row.id)
    db.commit()
    hub = get_remote_socket_hub()
    for sid in expired_ids:
        hub.invalidate_session(sid, closed=True)
    return len(expired_ids)


def close_active_remote_sessions_on_startup(
    db: Session, *, commit: bool = True
) -> int:
    """Platform 重启后关闭进行中远控，避免复用 stale signaling / Runner 侧旧 PC。"""
    now = utcnow()
    rows = list(
        db.scalars(
            select(DeviceRemoteSessionRow).where(
                DeviceRemoteSessionRow.status.in_(tuple(_ACTIVE))
            )
        ).all()
    )
    for row in rows:
        row.status = "closed"
        row.closed_at = now
        row.error_message = "platform_restarted"
        row.signaling_json = "{}"
        _close_participants(db, row, now)
        device_log_bus.drop(row.id)
    if commit:
        db.commit()
    return len(rows)


def _lock_device_for_remote_session(
    db: Session, device_id: str
) -> DeviceRow | None:
    bind = db.get_bind()
    dialect = getattr(getattr(bind, "dialect", None), "name", "")
    if dialect and dialect != "sqlite":
        stmt = (
            select(DeviceRow)
            .where(DeviceRow.id == device_id)
            .with_for_update()
        )
        return db.scalars(stmt.execution_options(populate_existing=True)).first()
    locked = db.execute(
        update(DeviceRow)
        .where(DeviceRow.id == device_id)
        .values(updated_at=DeviceRow.updated_at)
        .execution_options(synchronize_session=False)
    )
    if getattr(locked, "rowcount", 0) != 1:
        return None
    return db.get(DeviceRow, device_id, populate_existing=True)


def create_remote_session(
    db: Session,
    device_id: str,
    body: DeviceRemoteSessionCreate,
    auth: AuthContext,
) -> DeviceRemoteSessionOut:
    expire_remote_sessions(db)
    if auth.kind != "user" or not auth.user_id:
        raise PermissionError("仅登录用户可开启远控")

    device = db_get(db, DeviceRow, device_id)
    if device is None:
        raise LookupError("设备不存在")
    if not can_user_use_device(db, auth, device):
        raise PermissionError("无权使用该设备")
    from ..execution.devices.board import visible_tr_device_ids

    if device.id not in visible_tr_device_ids(db, auth=auth):
        raise PermissionError("设备不在当前用户可用资源范围内")

    # Lock DeviceRow before checking mutable occupancy/reservation/session state.
    device = _lock_device_for_remote_session(db, device_id)
    if device is None:
        raise LookupError("设备不存在")
    if device.admin_disabled:
        raise PermissionError("设备维护中，无法远控")
    if (device.busy_job_id or "").strip():
        raise PermissionError("设备正被任务占用，无法远控")

    res_id = (device.reservation_id or "").strip()
    if not res_id:
        raise PermissionError("请先占用设备再开启远控")
    reservation = db_get(db, DeviceReservationRow, res_id)
    if reservation is None or reservation.status != "active":
        raise PermissionError("设备占用已失效，请重新占用")
    if reservation.user_id != auth.user_id:
        raise PermissionError("仅占用人可开启远控")

    platform = (device.platform or "").strip().lower()
    if platform not in ("android", "ios"):
        raise PermissionError("当前仅支持 Android / iOS 远控")
    caps = _caps_for_platform(platform)

    existing = db.scalars(
        select(DeviceRemoteSessionRow).where(
            DeviceRemoteSessionRow.device_id == device.id,
            DeviceRemoteSessionRow.status.in_(tuple(_ACTIVE)),
        )
    ).first()
    if existing is not None:
        if existing.user_id == auth.user_id:
            if not _has_other_active_controller(db, existing.id, auth.user_id):
                _ensure_controller_participant(db, existing)
                db.commit()
            get_remote_socket_hub().invalidate_session(existing.id, closed=False)
            return _session_out(db, existing, auth=auth, include_token=True)
        raise PermissionError("该设备已有进行中的远控会话")

    runner_id = (device.runner_id or "").strip()
    limit = max_remote_sessions_per_runner()
    if limit > 0 and runner_id:
        active_n = _count_active_remote_for_runner(db, runner_id)
        if active_n >= limit:
            raise PermissionError(
                f"Runner 远控并发已满（{active_n}/{limit}），请关闭其他会话或稍后再试"
            )

    now = utcnow()
    minutes = int(body.duration_minutes or 60)
    row = DeviceRemoteSessionRow(
        id=new_id(),
        device_id=device.id,
        runner_id=device.runner_id,
        udid=device.udid or "",
        platform=platform,
        reservation_id=res_id,
        user_id=auth.user_id,
        username=auth.username or "",
        status="pending",
        capabilities_json=json.dumps(caps, ensure_ascii=False),
        signaling_json="{}",
        max_viewers=int(body.max_viewers),
        created_at=now,
        expires_at=now + timedelta(minutes=minutes),
    )
    db.add(row)
    try:
        db.flush()
        _ensure_controller_participant(db, row)
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise PermissionError("该设备已有进行中的远控会话") from exc
    db.refresh(row)
    get_remote_socket_hub().invalidate_session(row.id, closed=False)
    return _session_out(db, row, auth=auth, include_token=True)


def get_remote_session(
    db: Session, session_id: str, auth: AuthContext
) -> DeviceRemoteSessionOut:
    expire_remote_sessions(db)
    row = db_get(db, DeviceRemoteSessionRow, session_id)
    if row is None:
        raise LookupError("远控会话不存在")
    _assert_session_access(db, auth, row)
    return _session_out(
        db, row, auth=auth, include_token=(auth.kind == "user")
    )


def close_remote_session(
    db: Session, session_id: str, auth: AuthContext, *, reason: str = ""
) -> DeviceRemoteSessionOut:
    row = db_get(db, DeviceRemoteSessionRow, session_id)
    if row is None:
        raise LookupError("远控会话不存在")
    _assert_session_access(db, auth, row)
    if not can_manage_remote_session(db, row, auth):
        raise PermissionError("旁观者不能关闭远控会话")
    if row.status in _ACTIVE:
        row.status = "closed"
        row.closed_at = utcnow()
        if reason:
            row.error_message = reason[:512]
        _close_participants(db, row, row.closed_at)
        db.commit()
        db.refresh(row)
        device_log_bus.drop(session_id)
    return _session_out(db, row, auth=auth, include_token=False)


def close_sessions_for_reservation(db: Session, reservation_id: str) -> int:
    """占用释放时关闭关联远控。"""
    rid = (reservation_id or "").strip()
    if not rid:
        return 0
    now = utcnow()
    n = 0
    rows = list(
        db.scalars(
            select(DeviceRemoteSessionRow).where(
                DeviceRemoteSessionRow.reservation_id == rid,
                DeviceRemoteSessionRow.status.in_(tuple(_ACTIVE)),
            )
        ).all()
    )
    for row in rows:
        row.status = "closed"
        row.closed_at = now
        row.error_message = row.error_message or "reservation_released"
        _close_participants(db, row, now)
        device_log_bus.drop(row.id)
        n += 1
    return n


def list_runner_commands(
    db: Session, auth: AuthContext, *, runner_id: str = ""
) -> list[DeviceRemoteCommandOut]:
    expire_remote_sessions(db)
    if auth.kind != "runner":
        raise PermissionError("仅 Runner Token 可拉取远控指令")
    rid = (runner_id or auth.runner_id or "").strip()
    if not rid:
        raise PermissionError("缺少 runner_id")
    if auth.runner_id and auth.runner_id != rid:
        raise PermissionError("Runner Token 与 runner_id 不匹配")
    rows = list(
        db.scalars(
            select(DeviceRemoteSessionRow).where(
                DeviceRemoteSessionRow.runner_id == rid,
                DeviceRemoteSessionRow.status.in_(("pending", "ready", "connected")),
            )
        ).all()
    )
    return [
        DeviceRemoteCommandOut(
            session_id=r.id,
            device_id=r.device_id,
            udid=r.udid,
            platform=r.platform,
            status=r.status,
            capabilities=list(r.capabilities),
            expires_at=r.expires_at,
            ice_servers=_ice_servers(r),
        )
        for r in rows
    ]


def list_prewarm_hints(
    db: Session, auth: AuthContext, *, runner_id: str = ""
) -> list[DeviceRemotePrewarmHintOut]:
    """已占用、尚无 active 远控会话的设备 — Runner 占用后 soft prewarm。"""
    expire_remote_sessions(db)
    if auth.kind != "runner":
        raise PermissionError("仅 Runner Token 可拉取 prewarm 提示")
    rid = (runner_id or auth.runner_id or "").strip()
    if not rid:
        raise PermissionError("缺少 runner_id")
    if auth.runner_id and auth.runner_id != rid:
        raise PermissionError("Runner Token 与 runner_id 不匹配")

    devices = list(
        db.scalars(
            select(DeviceRow).where(
                DeviceRow.runner_id == rid,
                DeviceRow.reservation_id.isnot(None),
                DeviceRow.reservation_id != "",
            )
        ).all()
    )
    hints: list[DeviceRemotePrewarmHintOut] = []
    for device in devices:
        res_id = (device.reservation_id or "").strip()
        if not res_id:
            continue
        reservation = db_get(db, DeviceReservationRow, res_id)
        if reservation is None or reservation.status != "active":
            continue
        platform = (device.platform or "").strip().lower()
        if platform not in ("android", "ios"):
            continue
        existing = db.scalars(
            select(DeviceRemoteSessionRow).where(
                DeviceRemoteSessionRow.device_id == device.id,
                DeviceRemoteSessionRow.status.in_(tuple(_ACTIVE)),
            )
        ).first()
        if existing is not None:
            continue
        hints.append(
            DeviceRemotePrewarmHintOut(
                device_id=device.id,
                udid=device.udid or "",
                platform=platform,
            )
        )
    return hints


def update_runner_status(
    db: Session,
    session_id: str,
    auth: AuthContext,
    *,
    status: str,
    error_message: str = "",
    capabilities: list[str] | None = None,
) -> DeviceRemoteSessionOut:
    row = db_get(db, DeviceRemoteSessionRow, session_id)
    if row is None:
        raise LookupError("远控会话不存在")
    _assert_session_access(db, auth, row)
    st = (status or "").strip().lower()
    if st not in ("ready", "connected", "failed", "closed"):
        raise ValueError("非法 status")
    if row.status not in _ACTIVE:
        # 已关闭/失败/过期的会话不可被迟到或重放的 Runner 上报复活；保持原状返回。
        return _session_out(db, row)
    row.status = st
    if error_message:
        row.error_message = error_message[:512]
    if capabilities is not None:
        row.capabilities = capabilities
    if st in ("failed", "closed"):
        row.closed_at = utcnow()
        _close_participants(db, row, row.closed_at)
        device_log_bus.drop(session_id)
        get_remote_socket_hub().invalidate_session(session_id, closed=True)
    else:
        get_remote_socket_hub().invalidate_session(session_id, closed=False)
    db.commit()
    db.refresh(row)
    return _session_out(db, row)


def issue_device_log_stream_token(
    db: Session, session_id: str, auth: AuthContext
) -> dict[str, Any]:
    if auth.kind != "user":
        raise PermissionError(msg.AUTH_USER_LOGIN_REQUIRED)
    row = db_get(db, DeviceRemoteSessionRow, session_id)
    if row is None:
        raise LookupError("远控会话不存在")
    _assert_session_access(db, auth, row)
    if row.status not in _ACTIVE:
        raise PermissionError("远控会话已结束")
    ttl_min = stream_token_minutes()
    return {
        "access_token": create_device_log_stream_token(
            sub=auth.user_id,
            role=auth.role,
            username=auth.username,
            session_id=session_id,
            minutes=ttl_min,
        ),
        "expires_in": ttl_min * 60,
        "token_type": "device_log_stream",
    }


def ingest_device_logs(
    db: Session,
    session_id: str,
    auth: AuthContext,
    lines: list[str],
) -> dict[str, int]:
    if auth.kind != "runner":
        raise PermissionError("仅 Runner 可投递设备日志")
    row = db_get(db, DeviceRemoteSessionRow, session_id)
    if row is None:
        raise LookupError("远控会话不存在")
    _assert_session_access(db, auth, row)
    if row.status not in _ACTIVE:
        raise PermissionError("远控会话已结束")
    accepted = device_log_bus.append(session_id, list(lines or []))
    return {"accepted": accepted}


def request_device_log_control(
    db: Session,
    session_id: str,
    auth: AuthContext,
    *,
    name: str,
    payload: dict[str, Any] | None = None,
) -> None:
    """向 Runner 投递 log.start/stop/clear。火管数据不走此通道。"""
    row = db_get(db, DeviceRemoteSessionRow, session_id)
    if row is None:
        raise LookupError("远控会话不存在")
    _assert_session_access(db, auth, row)
    if row.status not in _ACTIVE:
        raise PermissionError("远控会话已结束")
    command = (name or "").strip()
    if command == "log.clear" and participant_role(db, row, auth) != "controller":
        raise PermissionError("旁观者为只读，不能清空设备日志")
    if command not in ("log.start", "log.stop", "log.clear"):
        raise ValueError("不支持的日志控制命令")
    if command == "log.start" and isinstance(payload, dict):
        raw_tag = str(payload.get("tag") or "").strip()
        if raw_tag and (
            raw_tag.startswith("-") or not _SAFE_LOG_TAG_RE.fullmatch(raw_tag)
        ):
            raise ValueError("非法 logcat tag")
    with _signaling_lock(session_id):
        row = _load_session_for_signaling_update(db, session_id)
        if row is None or row.status not in _ACTIVE:
            raise PermissionError("远控会话已结束")
        event = {
            "t": command,
            "name": command,
            "request_id": new_id(),
            **dict(payload or {}),
        }
        envelope = {
            "channel": "command",
            "type": "request",
            "name": command,
            "request_id": event["request_id"],
            "participant_id": "",
            "payload": event,
        }
        if not get_remote_socket_hub().publish(
            session_id, envelope, target_role="runner"
        ):
            _media_enqueue(row, for_role="runner", message=event)
        db.commit()


def assert_device_log_stream_access(
    db: Session, session_id: str, auth: AuthContext
) -> None:
    if auth.stream_session_id and auth.stream_session_id != session_id:
        raise PermissionError(msg.DEVICE_LOG_STREAM_TOKEN_SCOPED)
    if not auth.stream_session_id:
        raise PermissionError(msg.DEVICE_LOG_STREAM_TOKEN_SCOPED)
    expire_remote_sessions(db)
    row = db_get(db, DeviceRemoteSessionRow, session_id)
    if row is None:
        raise LookupError("远控会话不存在")
    if row.status not in _ACTIVE:
        raise PermissionError("远控会话已结束")
    # 短时票已绑定 session_id；再核对账号未停用且参与者仍在席（被踢或关闭后立即拒绝）。
    if auth.kind == "user" and auth.user_id:
        user = db_get(db, UserRow, auth.user_id)
        if user is None or user.disabled:
            raise PermissionError(msg.AUTH_USER_DISABLED)
        if auth.user_id == row.user_id:
            return
        if _participant_for_user(db, row.id, auth.user_id):
            return
        latest = _latest_participant_for_user(db, row.id, auth.user_id)
        if latest is not None and latest.status not in _PARTICIPANT_ACTIVE:
            raise PermissionError("远控参与者已离开")
        if is_platform_admin(auth):
            return
        raise PermissionError("无权操作该远控会话")
