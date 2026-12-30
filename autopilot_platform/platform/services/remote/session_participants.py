"""设备远控会话参与者管理、权限判定与基础会话队列锁辅助。"""

from __future__ import annotations

import json
import threading
import weakref
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from autopilot_platform.core.schemas import (
    DeviceRemoteParticipantJoinIn,
    DeviceRemoteParticipantOut,
    DeviceRemoteSessionOut,
    DeviceRemoteTransportOut,
    IceServerOut,
)

from ...auth import AuthContext
from ...core.models import (
    DeviceRemoteParticipantRow,
    DeviceRemoteSessionRow,
    DeviceRow,
    RunnerRow,
    db_get,
    new_id,
    utcnow,
)
from ...core.security import (
    create_device_remote_token,
    create_turn_credentials,
)
from ...core.settings import is_production, turn_enabled, turn_urls
from ...tenancy.organizations import org_member_role
from ...tenancy.projects import is_platform_admin
from .hub import get_remote_socket_hub
from .policy import can_user_manage_device, can_user_use_device

_ACTIVE = frozenset({"pending", "ready", "connected"})
_PARTICIPANT_ACTIVE = frozenset({"joining", "connected"})
_SIGNALING_LOCKS_GUARD = threading.Lock()
_SIGNALING_LOCKS: weakref.WeakValueDictionary[str, threading.RLock] = (
    weakref.WeakValueDictionary()
)


def _signaling_lock(session_id: str) -> threading.RLock:
    sid = (session_id or "").strip() or "_default"
    with _SIGNALING_LOCKS_GUARD:
        lock = _SIGNALING_LOCKS.get(sid)
        if lock is None:
            lock = threading.RLock()
            _SIGNALING_LOCKS[sid] = lock
        return lock


def _load_session_for_signaling_update(
    db: Session, session_id: str
) -> DeviceRemoteSessionRow | None:
    bind = db.get_bind()
    dialect = getattr(getattr(bind, "dialect", None), "name", "")
    stmt = select(DeviceRemoteSessionRow).where(
        DeviceRemoteSessionRow.id == session_id
    )
    if dialect and dialect != "sqlite":
        stmt = stmt.with_for_update()
    return db.scalars(stmt.execution_options(populate_existing=True)).first()


def _ice_servers(row: DeviceRemoteSessionRow) -> list[IceServerOut]:
    urls = list(turn_urls())
    stun_urls = [url for url in urls if url.startswith(("stun:", "stuns:"))]
    relay_urls = [url for url in urls if url.startswith(("turn:", "turns:"))]
    out: list[IceServerOut] = []
    if stun_urls:
        out.append(IceServerOut(urls=stun_urls))
    if turn_enabled() and relay_urls:
        username, credential, _expires_at = create_turn_credentials(
            row.id,
            expires_at=row.expires_at,
        )
        out.append(
            IceServerOut(
                urls=relay_urls,
                username=username,
                credential=credential,
            )
        )
    return out


def _signaling_load(row: DeviceRemoteSessionRow) -> dict[str, Any]:
    try:
        raw = json.loads(row.signaling_json or "{}")
        return raw if isinstance(raw, dict) else {}
    except (TypeError, ValueError, json.JSONDecodeError):
        return {}


def _signaling_save(row: DeviceRemoteSessionRow, data: dict[str, Any]) -> None:
    row.signaling_json = json.dumps(data, ensure_ascii=False)


def _enqueue(
    row: DeviceRemoteSessionRow, *, for_role: str, message: dict[str, Any]
) -> None:
    data = _signaling_load(row)
    key = f"to_{for_role}"
    queue = list(data.get(key) or [])
    queue.append(message)
    # 防止无限堆积
    data[key] = queue[-50:]
    _signaling_save(row, data)


def _dequeue(
    row: DeviceRemoteSessionRow,
    *,
    for_role: str,
    participant_id: str = "",
) -> list[dict[str, Any]]:
    """browser 带 participant_id 时只取本路 SDP，其余留在队列给其他旁观/控制者。"""
    data = _signaling_load(row)
    key = f"to_{for_role}"
    queue = list(data.get(key) or [])
    pid = (participant_id or "").strip()
    if for_role != "browser" or not pid:
        data[key] = []
        _signaling_save(row, data)
        return queue
    mine: list[dict[str, Any]] = []
    rest: list[dict[str, Any]] = []
    for queued in queue:
        queued_pid = str(queued.get("participant_id") or "").strip()
        if not queued_pid or queued_pid == pid:
            mine.append(queued)
        else:
            rest.append(queued)
    data[key] = rest
    _signaling_save(row, data)
    return mine


def _ensure_controller_participant(
    db: Session,
    row: DeviceRemoteSessionRow,
) -> DeviceRemoteParticipantRow:
    existing = _participant_for_user(db, row.id, row.user_id)
    if existing is not None:
        existing.role = "controller"
        existing.status = "connected"
        existing.last_seen_at = utcnow()
        return existing
    now = utcnow()
    participant = DeviceRemoteParticipantRow(
        id=new_id(),
        session_id=row.id,
        user_id=row.user_id,
        username=row.username or "",
        role="controller",
        connection_id=f"controller-{row.user_id}",
        status="connected",
        joined_at=now,
        last_seen_at=now,
    )
    db.add(participant)
    return participant


def _close_participants(
    db: Session,
    row: DeviceRemoteSessionRow,
    closed_at: Any,
) -> None:
    participants = list(
        db.scalars(
            select(DeviceRemoteParticipantRow).where(
                DeviceRemoteParticipantRow.session_id == row.id,
                DeviceRemoteParticipantRow.status.in_(
                    tuple(_PARTICIPANT_ACTIVE)
                ),
            )
        ).all()
    )
    for participant in participants:
        participant.status = "left"
        participant.left_at = closed_at
        participant.last_seen_at = closed_at
    event = {
        "channel": "event",
        "type": "event",
        "name": "session.closed",
        "request_id": "",
        "participant_id": "",
        "payload": {"status": row.status, "reason": row.error_message or ""},
    }
    socket_hub = get_remote_socket_hub()
    socket_hub.notify_and_close_session(row.id, event)


def _participant_for_user(
    db: Session,
    session_id: str,
    user_id: str,
) -> DeviceRemoteParticipantRow | None:
    if not user_id:
        return None
    return db.scalars(
        select(DeviceRemoteParticipantRow).where(
            DeviceRemoteParticipantRow.session_id == session_id,
            DeviceRemoteParticipantRow.user_id == user_id,
            DeviceRemoteParticipantRow.status.in_(tuple(_PARTICIPANT_ACTIVE)),
        )
    ).first()


def _has_other_active_controller(
    db: Session,
    session_id: str,
    exclude_user_id: str,
) -> bool:
    return (
        db.scalars(
            select(DeviceRemoteParticipantRow).where(
                DeviceRemoteParticipantRow.session_id == session_id,
                DeviceRemoteParticipantRow.role == "controller",
                DeviceRemoteParticipantRow.status.in_(tuple(_PARTICIPANT_ACTIVE)),
                DeviceRemoteParticipantRow.user_id != (exclude_user_id or ""),
            )
        ).first()
        is not None
    )


def _latest_participant_for_user(
    db: Session,
    session_id: str,
    user_id: str,
) -> DeviceRemoteParticipantRow | None:
    if not user_id:
        return None
    return db.scalars(
        select(DeviceRemoteParticipantRow)
        .where(
            DeviceRemoteParticipantRow.session_id == session_id,
            DeviceRemoteParticipantRow.user_id == user_id,
        )
        .order_by(DeviceRemoteParticipantRow.joined_at.desc())
    ).first()


def _resolve_user_participant_role(
    db: Session,
    row: DeviceRemoteSessionRow,
    user_id: str,
    *,
    default_non_owner: str = "viewer",
) -> tuple[str, str]:
    if not user_id:
        return "", default_non_owner
    active = _participant_for_user(db, row.id, user_id)
    if row.status not in _ACTIVE:
        return (active.id if active is not None else "", default_non_owner)
    if active is not None:
        return active.id, active.role
    if user_id == row.user_id:
        if _has_other_active_controller(db, row.id, user_id):
            return "", "viewer"
        latest = _latest_participant_for_user(db, row.id, user_id)
        if latest is not None and (
            latest.status == "left" or latest.role != "controller"
        ):
            return "", "viewer"
        return "", "controller"
    return "", default_non_owner


def _active_participant_ids(db: Session, session_id: str) -> set[str]:
    return {
        participant.id
        for participant in db.scalars(
            select(DeviceRemoteParticipantRow).where(
                DeviceRemoteParticipantRow.session_id == session_id,
                DeviceRemoteParticipantRow.status.in_(tuple(_PARTICIPANT_ACTIVE)),
            )
        ).all()
        if participant.id
    }


def _session_out(
    db: Session,
    row: DeviceRemoteSessionRow,
    *,
    auth: AuthContext | None = None,
    include_token: bool = False,
) -> DeviceRemoteSessionOut:
    token = ""
    if include_token and auth and auth.kind == "user":
        token = create_device_remote_token(
            sub=auth.user_id,
            role=auth.role or "operator",
            username=auth.username,
            session_id=row.id,
            device_id=row.device_id,
            runner_id=row.runner_id,
        )
    participant_id = ""
    role_for_user = ""
    if auth and auth.kind == "runner":
        role_for_user = "controller"
    elif auth and auth.kind == "user":
        participant_id, role_for_user = _resolve_user_participant_role(
            db, row, auth.user_id, default_non_owner="viewer"
        )
    viewer_count = len(
        list(
            db.scalars(
                select(DeviceRemoteParticipantRow).where(
                    DeviceRemoteParticipantRow.session_id == row.id,
                    DeviceRemoteParticipantRow.role == "viewer",
                    DeviceRemoteParticipantRow.status.in_(
                        tuple(_PARTICIPANT_ACTIVE)
                    ),
                )
            ).all()
        )
    )
    return DeviceRemoteSessionOut(
        id=row.id,
        device_id=row.device_id,
        runner_id=row.runner_id,
        udid=row.udid or "",
        platform=row.platform or "",
        reservation_id=row.reservation_id or "",
        user_id=row.user_id or "",
        username=row.username or "",
        status=row.status,
        capabilities=list(row.capabilities),
        error_message=row.error_message or "",
        created_at=row.created_at,
        expires_at=row.expires_at,
        closed_at=row.closed_at,
        access_token=token,
        signaling_base_path=f"/api/v1/device-remote-sessions/{row.id}",
        participant_id=participant_id,
        participant_role=role_for_user,
        viewer_count=viewer_count,
        max_viewers=int(
            getattr(row, "max_viewers", 5)
            if getattr(row, "max_viewers", None) is not None
            else 5
        ),
        ice_servers=_ice_servers(row),
        transport=DeviceRemoteTransportOut(
            signaling="ws",
            media="ws",
            command="ws",
            websocket_path=f"/api/v1/device-remote-sessions/{row.id}/ws",
        ),
    )


def _assert_user_may_use_session_device(
    db: Session, auth: AuthContext, row: DeviceRemoteSessionRow
) -> None:
    """Live re-check: removed org members / revoked users lose session access."""
    device = db_get(db, DeviceRow, row.device_id)
    if device is None:
        return
    if not can_user_use_device(db, auth, device):
        raise PermissionError("无权操作该远控会话")
    runner = db_get(db, RunnerRow, device.runner_id)
    org_id = (getattr(runner, "org_id", None) or "").strip() if runner else ""
    if org_id and org_member_role(db, auth.user_id, org_id) is None:
        raise PermissionError("无权操作该远控会话")


def _assert_session_access(
    db: Session, auth: AuthContext, row: DeviceRemoteSessionRow
) -> None:
    if is_platform_admin(auth):
        return
    if auth.kind == "runner":
        if is_production() and not (auth.runner_id or "").strip():
            raise PermissionError("生产环境拒绝无 scope 的全局 Runner Token 操作远控会话")
        if not auth.runner_id or auth.runner_id == row.runner_id:
            return
        raise PermissionError("无权操作该远控会话")
    if auth.kind == "user" and auth.user_id == row.user_id:
        _assert_user_may_use_session_device(db, auth, row)
        return
    if auth.kind == "user" and _participant_for_user(db, row.id, auth.user_id):
        _assert_user_may_use_session_device(db, auth, row)
        return
    raise PermissionError("无权操作该远控会话")


def participant_role(
    db: Session,
    row: DeviceRemoteSessionRow,
    auth: AuthContext,
) -> str:
    """设备控制角色（触控/命令）。

    platform admin **不**自动升为 controller，避免运维账号误控真机。
    Runner Token 代表设备侧执行者，仍视为可投递控制面消息。
    """
    if auth.kind == "runner":
        return "controller"
    if auth.kind == "user":
        if row.status not in _ACTIVE:
            return ""
        _pid, resolved_role = _resolve_user_participant_role(
            db, row, auth.user_id, default_non_owner=""
        )
        return resolved_role
    return ""


def can_manage_remote_session(
    db: Session,
    row: DeviceRemoteSessionRow,
    auth: AuthContext,
) -> bool:
    """运维权：关闭会话、强踢、转移控制权。占用者(host)与当前 controller、platform admin。"""
    if is_platform_admin(auth):
        return True
    if auth.kind == "user" and auth.user_id == row.user_id:
        return True
    return participant_role(db, row, auth) == "controller"


def _participant_out(
    row: DeviceRemoteParticipantRow,
) -> DeviceRemoteParticipantOut:
    return DeviceRemoteParticipantOut(
        id=row.id,
        session_id=row.session_id,
        user_id=row.user_id,
        username=row.username or "",
        role=row.role,
        connection_id=row.connection_id or "",
        status=row.status,
        joined_at=row.joined_at,
        last_seen_at=row.last_seen_at,
        left_at=row.left_at,
    )


def _publish_peer_control(
    row: DeviceRemoteSessionRow,
    *,
    name: str,
    payload: dict[str, Any],
) -> None:
    """通知 Runner（拆 Peer）与在线 browser（角色/离开）。"""
    body = {"type": name, **payload}
    envelope = {
        "channel": "event",
        "type": "event",
        "name": name,
        "request_id": "",
        "participant_id": str(body.get("participant_id") or ""),
        "payload": body,
    }
    hub = get_remote_socket_hub()
    hub.publish(row.id, envelope, target_role="browser")
    hub.publish(row.id, envelope, target_role="runner")
    _enqueue(row, for_role="runner", message=body)


def join_remote_session(
    db: Session,
    session_id: str,
    body: DeviceRemoteParticipantJoinIn,
    auth: AuthContext,
) -> DeviceRemoteSessionOut:
    if auth.kind != "user" or not auth.user_id:
        raise PermissionError("仅登录用户可加入远控")
    with _signaling_lock(session_id):
        row = _load_session_for_signaling_update(db, session_id)
        if row is None:
            raise LookupError("远控会话不存在")
        if row.status not in _ACTIVE:
            raise PermissionError("远控会话已结束")
        device = db_get(db, DeviceRow, row.device_id)
        if device is None or not can_user_use_device(db, auth, device):
            raise PermissionError("无权旁观该设备")
        if auth.user_id != row.user_id and not (
            is_platform_admin(auth) or can_user_manage_device(db, auth, device)
        ):
            raise PermissionError("仅管理员可旁观他人远控")
        if auth.user_id == row.user_id and not _has_other_active_controller(
            db, row.id, auth.user_id
        ):
            # 仅当无其他控制者时，会话主人 join 保持 controller；已交权后按 viewer 入席避免双控制者。
            _ensure_controller_participant(db, row)
            db.commit()
        else:
            existing = _participant_for_user(db, row.id, auth.user_id)
            if existing is None:
                viewer_count = int(
                    db.scalar(
                        select(func.count())
                        .select_from(DeviceRemoteParticipantRow)
                        .where(
                            DeviceRemoteParticipantRow.session_id == row.id,
                            DeviceRemoteParticipantRow.role == "viewer",
                            DeviceRemoteParticipantRow.status.in_(
                                tuple(_PARTICIPANT_ACTIVE)
                            ),
                        )
                    )
                    or 0
                )
                if viewer_count >= int(row.max_viewers or 0):
                    raise PermissionError("远控旁观人数已达上限")
                now = utcnow()
                existing = DeviceRemoteParticipantRow(
                    id=new_id(),
                    session_id=row.id,
                    user_id=auth.user_id,
                    username=auth.username or "",
                    role="viewer",
                    connection_id=(body.connection_id or new_id())[:128],
                    status="connected",
                    joined_at=now,
                    last_seen_at=now,
                )
                db.add(existing)
            else:
                existing.status = "connected"
                existing.last_seen_at = utcnow()
                if body.connection_id:
                    existing.connection_id = body.connection_id[:128]
            db.commit()
    get_remote_socket_hub().invalidate_session(row.id, closed=False)
    return _session_out(db, row, auth=auth, include_token=True)


def join_device_remote_session(
    db: Session,
    device_id: str,
    body: DeviceRemoteParticipantJoinIn,
    auth: AuthContext,
) -> DeviceRemoteSessionOut:
    row = db.scalars(
        select(DeviceRemoteSessionRow).where(
            DeviceRemoteSessionRow.device_id == device_id,
            DeviceRemoteSessionRow.status.in_(tuple(_ACTIVE)),
        )
    ).first()
    if row is None:
        raise LookupError("该设备没有进行中的远控会话")
    return join_remote_session(db, row.id, body, auth)


def list_remote_participants(
    db: Session,
    session_id: str,
    auth: AuthContext,
) -> list[DeviceRemoteParticipantOut]:
    row = db_get(db, DeviceRemoteSessionRow, session_id)
    if row is None:
        raise LookupError("远控会话不存在")
    _assert_session_access(db, auth, row)
    participants = list(
        db.scalars(
            select(DeviceRemoteParticipantRow).where(
                DeviceRemoteParticipantRow.session_id == session_id,
                DeviceRemoteParticipantRow.status.in_(
                    tuple(_PARTICIPANT_ACTIVE)
                ),
            )
        ).all()
    )
    out = [_participant_out(item) for item in participants]
    for item in out:
        # connection_id 仅作自身信息标签，不向其他参与者暴露。
        if auth.kind != "user" or item.user_id != auth.user_id:
            item.connection_id = ""
    return out


def leave_remote_participant(
    db: Session,
    session_id: str,
    participant_id: str,
    auth: AuthContext,
) -> DeviceRemoteParticipantOut:
    with _signaling_lock(session_id):
        session = _load_session_for_signaling_update(db, session_id)
        participant = db_get(db, DeviceRemoteParticipantRow, participant_id)
        if session is None or participant is None or participant.session_id != session_id:
            raise LookupError("远控参与者不存在")
        can_manage = (
            is_platform_admin(auth)
            or auth.user_id == session.user_id
            or auth.user_id == participant.user_id
        )
        if auth.kind != "user" or not can_manage:
            raise PermissionError("无权移除该参与者")
        if participant.role == "controller" and auth.user_id != participant.user_id:
            raise PermissionError("请通过关闭会话结束控制者连接")
        participant.status = "left"
        participant.left_at = utcnow()
        participant.last_seen_at = participant.left_at
        _publish_peer_control(
            session,
            name="participant.left",
            payload={"participant_id": participant.id},
        )
        db.commit()
    hub = get_remote_socket_hub()
    hub.invalidate_session(session_id, closed=False)
    hub.close_participant_sockets(session_id, participant.id)
    db.refresh(participant)
    return _participant_out(participant)


def promote_remote_participant(
    db: Session,
    session_id: str,
    participant_id: str,
    auth: AuthContext,
) -> DeviceRemoteParticipantOut:
    with _signaling_lock(session_id):
        session = _load_session_for_signaling_update(db, session_id)
        target = db_get(db, DeviceRemoteParticipantRow, participant_id)
        if session is None or target is None or target.session_id != session_id:
            raise LookupError("远控参与者不存在")
        if not can_manage_remote_session(db, session, auth):
            raise PermissionError("仅控制者或平台管理员可转移控制权")
        if target.status not in _PARTICIPANT_ACTIVE:
            raise ValueError("目标参与者已离开")
        current = list(
            db.scalars(
                select(DeviceRemoteParticipantRow).where(
                    DeviceRemoteParticipantRow.session_id == session_id,
                    DeviceRemoteParticipantRow.role == "controller",
                    DeviceRemoteParticipantRow.status.in_(
                        tuple(_PARTICIPANT_ACTIVE)
                    ),
                )
            ).all()
        )
        for participant in current:
            if participant.id != target.id:
                participant.role = "viewer"
        target.role = "controller"
        target.last_seen_at = utcnow()
        # 不改 session.user_id：占用者仍是 host，交权只换 presenter。
        _publish_peer_control(
            session,
            name="control.transferred",
            payload={
                "participant_id": target.id,
                "controller_participant_id": target.id,
                "controller_user_id": target.user_id,
            },
        )
        db.commit()
    get_remote_socket_hub().invalidate_session(session_id, closed=False)
    db.refresh(target)
    return _participant_out(target)
