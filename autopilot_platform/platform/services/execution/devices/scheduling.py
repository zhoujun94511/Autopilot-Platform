"""设备池与占用看板。"""

from __future__ import annotations

from collections.abc import Collection
from datetime import datetime, timezone
from typing import Any

# noinspection PyPackageRequirements
from sqlalchemy import or_, select, update
# noinspection PyPackageRequirements
from sqlalchemy.orm import Session, selectinload

from autopilot_platform.core.backends import backends_ok, required_backends
from autopilot_platform.core.constants import (
    DEVICE_STATE_CONFLICT,
    DEVICE_STATE_READY,
    DEVICE_STATES_SCHEDULABLE,
    JobStatus,
)
from ....core import api_messages as msg
from ....core.list_page import slice_page
from ....core.models import DeviceRow, JobRow, utcnow, db_get
from ...shared import BEST_EFFORT_ERRS, is_online
from ..job_claims import cancellation_ack_pending, cancellation_lease_cutoff
from ..resources.pools import device_allowed_for_project


def _remaining_seconds(expires_at, now) -> int:
    if expires_at is None:
        return 0
    if expires_at.tzinfo is None and now.tzinfo is not None:
        expires_at = expires_at.replace(tzinfo=timezone.utc)
    if now.tzinfo is None and expires_at.tzinfo is not None:
        now = now.replace(tzinfo=timezone.utc)
    return max(0, int((expires_at - now).total_seconds()))


def _is_not_expired(expires_at: datetime | None, now: datetime) -> bool:
    if expires_at is None:
        return True
    return _remaining_seconds(expires_at, now) > 0


# 人工预占原因标签（前端预设；写入 reason 前缀，便于摘要与日后远控旁路对齐）
_RESERVE_PURPOSE_TAGS: tuple[tuple[str, str], ...] = (
    ("[远控预留]", "远控预留"),
    ("[手工调试]", "手工调试"),
    ("[演示联调]", "演示联调"),
)


def parse_reservation_purpose(reason: str) -> str:
    text = (reason or "").strip()
    for tag, label in _RESERVE_PURPOSE_TAGS:
        if text.startswith(tag):
            return label
    return ""


def build_occupy_summary(
    *,
    busy_kind: str,
    busy_job_name: str = "",
    busy_job_id: str | None = None,
    busy_job_project_id: str = "",
    reservation_username: str = "",
    reservation_reason: str = "",
) -> str:
    """人读占用摘要：批跑占用 vs 人工预占。"""
    kind = (busy_kind or "").strip()
    if kind == "job":
        name = (busy_job_name or "").strip() or "批跑任务"
        jid = (busy_job_id or "").strip()
        short = f"{jid[:8]}…" if len(jid) > 8 else jid
        proj = (busy_job_project_id or "").strip()
        parts = ["批跑占用", name]
        if short:
            parts.append(short)
        if proj:
            parts.append(f"项目 {proj}")
        return " · ".join(parts)
    if kind == "reservation":
        user = (reservation_username or "").strip() or "用户"
        purpose = parse_reservation_purpose(reservation_reason)
        parts = ["人工预占", user]
        if purpose:
            parts.append(purpose)
        return " · ".join(parts)
    return ""


def _clear_multi_runner_note(device: DeviceRow) -> None:
    note = (device.health_note or "").strip()
    if note.startswith("multi-runner"):
        device.health_note = ""


def _runner_security_domain(runner) -> tuple[str, str]:
    """多租户设备安全域：(org_id, private_owner_user_id)。跨组织或跨私有 IDE 互不冲突、不泄 runner_id。"""
    if runner is None:
        return ("", "")
    from ...remote.policy import runner_is_private

    oid = (getattr(runner, "org_id", None) or "").strip()
    owner = (
        (getattr(runner, "owner_user_id", None) or "").strip()
        if runner_is_private(runner)
        else ""
    )
    return (oid, owner)


def _item_security_domain(item: dict) -> tuple[str, str]:
    """看板/列表字典对应的安全域，与 ``_runner_security_domain`` 严格同构。"""
    oid = str(item.get("runner_org_id") or "").strip()
    src = (
        str(item.get("registration_source") or "platform").strip().lower()
        or "platform"
    )
    raw_owner = str(item.get("owner_user_id") or "").strip()
    owner = raw_owner if (src == "ide" and raw_owner) else ""
    return (oid, owner)


def _active_device_hold(
    db: Session,
    device: DeviceRow,
    *,
    now: datetime | None = None,
) -> tuple[str, str, Any]:
    """返回设备当前生效的排他占用：(kind, ref_id, reservation_row_or_none)。

    kind ∈ {"job", "remote", "reservation", ""}。不触发 commit，可在事务中途安全调用。
    """
    from ....core.models import DeviceRemoteSessionRow, DeviceReservationRow

    cur = now or utcnow()
    jid = (device.busy_job_id or "").strip()
    if jid:
        return ("job", jid, None)

    active_res = None
    for res_row in db.scalars(
        select(DeviceReservationRow)
        .where(
            DeviceReservationRow.device_id == device.id,
            DeviceReservationRow.status == "active",
        )
        .order_by(DeviceReservationRow.start_at.desc())
    ).all():
        if _is_not_expired(res_row.expires_at, cur):
            active_res = res_row
            break

    for remote_row in db.scalars(
        select(DeviceRemoteSessionRow).where(
            DeviceRemoteSessionRow.device_id == device.id,
            DeviceRemoteSessionRow.status.in_(("pending", "ready", "connected")),
        )
    ).all():
        if _is_not_expired(remote_row.expires_at, cur):
            return ("remote", str(remote_row.id), active_res)

    if active_res is not None:
        return ("reservation", str(active_res.id), active_res)

    rid = (device.reservation_id or "").strip()
    if rid:
        linked = db_get(db, DeviceReservationRow, rid)
        if linked is None:
            return ("reservation", rid, None)
        if linked.status == "active" and _is_not_expired(linked.expires_at, cur):
            return ("reservation", str(linked.id), linked)

    return ("", "", None)


def reconcile_multi_runner_udids(
    db: Session,
    *,
    runner_id: str,
    seen_udids: set[str],
    now=None,
) -> None:
    """同一安全域（组织 / 私有 IDE owner）内多 Runner 同 UDID 在线冲突调和。

    策略（稳定优先，避免 last-heartbeat 抖动夺权）：
    - 不同组织或不同私有 IDE 互不干扰，避免模拟器默认 UDID / 伪造 UDID 跨租户 DoS 或泄露节点名
    - 同域内仅一台在线挂载 → 清除 conflict 标记（恢复为可调度语义由本机上报 state 决定）
    - 同域内多台在线且某台已 busy / 预占 / 远控中 → 占用侧保持；其余标 conflict
    - 同域内多台在线且皆空闲 → ``runner_id`` 字典序最小者为 primary，其余 conflict

    ``runner_id`` 为触发本次调和的心跳方（诊断用）；裁决只看同安全域在线 peer 集合。
    """
    if not seen_udids:
        return
    # 心跳方 id：供调试/断点；primary 裁决不依赖「谁先到」
    _heartbeat_runner_id = (runner_id or "").strip()
    now = now or utcnow()
    hold_priority = {"job": 0, "remote": 1, "reservation": 2}
    ordered_udids = sorted(seen_udids)
    all_peers = list(
        db.scalars(
            select(DeviceRow)
            .where(DeviceRow.udid.in_(ordered_udids))
            .options(selectinload(DeviceRow.runner))
        ).all()
    )
    peers_by_udid: dict[str, list[DeviceRow]] = {}
    for d in all_peers:
        peers_by_udid.setdefault(d.udid, []).append(d)
    for uid in ordered_udids:
        peers = peers_by_udid.get(uid, [])
        by_domain_all: dict[tuple[str, str], list[DeviceRow]] = {}
        for d in peers:
            if d.runner is not None:
                by_domain_all.setdefault(_runner_security_domain(d.runner), []).append(d)

        for domain_peers in by_domain_all.values():
            online = [
                d
                for d in domain_peers
                if d.runner is not None and is_online(d.runner.last_heartbeat_at, now=now)
            ]
            if not online:
                continue

            online_ids = {d.runner_id for d in online}
            occupied: list[tuple[int, int, str, DeviceRow, str, str]] = []
            for d in domain_peers:
                hold_kind, hold_ref, _ = _active_device_hold(db, d, now=now)
                if hold_kind:
                    occupied.append(
                        (
                            hold_priority.get(hold_kind, 9),
                            0 if d.runner_id in online_ids else 1,
                            d.runner_id,
                            d,
                            hold_kind,
                            hold_ref,
                        )
                    )
            if occupied:
                occupied.sort(key=lambda item: (item[0], item[1], item[2]))
                _, _, _, holder, hold_kind, hold_ref = occupied[0]
                primary_id = holder.runner_id
                hold_label = (
                    f"busy_job={hold_ref}"
                    if hold_kind == "job"
                    else f"{hold_kind}={hold_ref}"
                )
                reason = (
                    f"multi-runner conflict: UDID also active on {primary_id} "
                    f"({hold_label}); not schedulable here"
                    f" (heartbeat={_heartbeat_runner_id})"
                )
            elif len(online) <= 1:
                for d in online:
                    if (d.state or "").strip().lower() == DEVICE_STATE_CONFLICT:
                        d.state = DEVICE_STATE_READY
                        _clear_multi_runner_note(d)
                        d.updated_at = now
                continue
            else:
                def _idle_primary_key(dev: DeviceRow) -> tuple[int, str]:
                    st = (getattr(dev, "state", None) or "ready").strip().lower()
                    healthy = (
                        not bool(getattr(dev, "admin_disabled", False))
                        and (st in DEVICE_STATES_SCHEDULABLE or st == DEVICE_STATE_CONFLICT)
                    )
                    return (0 if healthy else 1, dev.runner_id)

                primary_id = min(online, key=_idle_primary_key).runner_id
                reason = (
                    f"multi-runner conflict: UDID also online on {primary_id}; "
                    f"primary wins until the other runner goes offline"
                    f" (heartbeat={_heartbeat_runner_id})"
                )

            for d in online:
                if d.runner_id == primary_id:
                    if (d.state or "").strip().lower() == DEVICE_STATE_CONFLICT:
                        d.state = DEVICE_STATE_READY
                        _clear_multi_runner_note(d)
                        d.updated_at = now
                    continue
                d.state = DEVICE_STATE_CONFLICT
                d.health_note = reason[:512]
                d.updated_at = now


def udid_exclusive_for_runner(
    db: Session,
    runner_id: str,
    udid: str,
    *,
    now=None,
) -> bool:
    """该 UDID 在当前 Runner 所属安全域内是否可独占调度。

    - 同安全域其它 Runner 行已 busy / 有有效预占 / 远控会话活跃 → 否
    - 同安全域其它 **在线且非 conflict** 的挂载 → 否（双主）
    - 同安全域其它在线但已标 conflict 且无占用 → 允许（本侧为 primary）
    """
    from ....core.models import RunnerRow

    uid = (udid or "").strip()
    if not uid:
        return False
    now = now or utcnow()
    self_runner = db_get(db, RunnerRow, runner_id)
    self_domain = _runner_security_domain(self_runner)
    rows = list(
        db.scalars(
            select(DeviceRow)
            .where(DeviceRow.udid == uid)
            .options(selectinload(DeviceRow.runner))
        ).all()
    )
    for d in rows:
        if d.runner_id == runner_id:
            continue
        if _runner_security_domain(d.runner) != self_domain:
            continue
        hold_kind, _, _ = _active_device_hold(db, d, now=now)
        if hold_kind:
            return False
        if d.runner is None or not is_online(d.runner.last_heartbeat_at, now=now):
            continue
        other_state = (getattr(d, "state", None) or "").strip().lower()
        if other_state != DEVICE_STATE_CONFLICT:
            return False
    return True


def _board_row_rank(item: dict) -> tuple:
    """看板去重排序：busy > 非 conflict > runner_id。"""
    state = (item.get("state") or "").strip().lower()
    busy = 0 if item.get("busy") else 1
    conflict = 0 if state != DEVICE_STATE_CONFLICT else 1
    return busy, conflict, str(item.get("runner_id") or "")


def _collapse_devices_by_udid(items: list[dict]) -> list[dict]:
    """同一安全域内同 UDID 多 Runner 在线时，看板只展示 primary 一行（跨租户/跨私有 IDE 绝不跨组折叠）。"""
    from autopilot_platform.core.constants import DEVICE_STATE_CONFLICT

    groups: dict[tuple[tuple[str, str], str], list[dict]] = {}
    for item in items:
        uid = str(item.get("udid") or "").strip()
        if not uid:
            continue
        key = (_item_security_domain(item), uid)
        groups.setdefault(key, []).append(item)

    out: list[dict] = []
    for key in sorted(groups.keys(), key=lambda k: (k[1], k[0])):
        peers = groups[key]
        primary = sorted(peers, key=_board_row_rank)[0]
        row = dict(primary)
        # 展示层容错：不把 conflict 副本和 multi-runner 告警推给用户
        if (row.get("state") or "").strip().lower() == DEVICE_STATE_CONFLICT:
            row["state"] = "ready"
        row["conflict"] = False
        note = (row.get("health_note") or "").strip()
        if note.startswith("multi-runner"):
            row["health_note"] = ""
        alt = sorted(
            {
                str(p.get("runner_id") or "")
                for p in peers
                if str(p.get("runner_id") or "")
                and str(p.get("runner_id") or "") != str(row.get("runner_id") or "")
            }
        )
        if alt:
            row["alt_runner_ids"] = alt
        out.append(row)
    return out


def _collect_tr_devices(
    db: Session,
    auth=None,
    *,
    project_id: str = "",
) -> list[dict]:
    """在线 TR 设备全量（折叠 + ACL 过滤后）。

    仅包含 Runner 心跳在线的设备；注册名单离线时只在 inventory API 可见。
    """
    from ....core.models import DeviceRemoteSessionRow, DeviceReservationRow, UserRow
    # 延迟：reservations → board → scheduling，避免模块顶循环依赖
    from ...remote.reservations import (
        can_user_manage_device,
        can_user_use_device,
        expire_reservations,
        runner_source,
    )

    now = utcnow()
    expire_reservations(db)
    rows = db.scalars(
        select(DeviceRow).options(selectinload(DeviceRow.runner)).order_by(DeviceRow.udid)
    ).all()
    job_ids = [d.busy_job_id for d in rows if (d.busy_job_id or "").strip()]
    jobs: dict[str, JobRow] = {}
    if job_ids:
        for j in db.scalars(select(JobRow).where(JobRow.id.in_(job_ids))).all():
            jobs[j.id] = j
    reservations = {
        row.device_id: row
        for row in db.scalars(
            select(DeviceReservationRow).where(
                DeviceReservationRow.status == "active"
            )
        ).all()
    }
    # 与 sessions._ACTIVE 对齐；勿 import sessions，避免 board ↔ remote 循环依赖
    active_remote = set(
        db.scalars(
            select(DeviceRemoteSessionRow.device_id).where(
                DeviceRemoteSessionRow.status.in_(
                    ("pending", "ready", "connected")
                )
            )
        ).all()
    )
    owner_ids = {
        (d.runner.owner_user_id or "").strip()
        for d in rows
        if d.runner is not None and (d.runner.owner_user_id or "").strip()
    }
    owner_names: dict[str, str] = {
        str(row.id): str(row.username)
        for row in (
            db.scalars(select(UserRow).where(UserRow.id.in_(owner_ids))).all()
            if owner_ids
            else []
        )
    }
    raw: list[dict] = []
    for d in rows:
        runner = d.runner
        if runner is None:
            continue
        runner_online = is_online(runner.last_heartbeat_at, now=now)
        if not runner_online:
            continue
        jid = (d.busy_job_id or "").strip() or None
        job = jobs.get(jid) if jid else None
        reservation = reservations.get(d.id)
        owner_id = (getattr(runner, "owner_user_id", None) or "").strip()
        source = runner_source(runner)
        state = getattr(d, "state", "") or "ready"
        busy_kind = "job" if jid else ("reservation" if reservation else "")
        job_name = (job.name if job else "") or ""
        job_project = (job.project_id if job else "") or ""
        res_user = reservation.username if reservation else ""
        res_reason = reservation.reason if reservation else ""
        health_note = getattr(d, "health_note", "") or ""
        raw.append(
            {
                "id": d.id,
                "udid": d.udid,
                "platform": d.platform,
                "name": d.name,
                "model": d.model,
                "os_version": getattr(d, "os_version", "") or "",
                "state": state,
                "conflict": (state or "").strip().lower() == DEVICE_STATE_CONFLICT,
                "admin_disabled": bool(getattr(d, "admin_disabled", False)),
                "backends": list(getattr(d, "backends", None) or []),
                "health_note": health_note,
                "labels": d.labels,
                "runner_id": d.runner_id,
                "runner_online": runner_online,
                "runner_org_id": (getattr(runner, "org_id", None) or "").strip(),
                "registration_source": source,
                "owner_user_id": owner_id,
                "owner_username": owner_names.get(owner_id, ""),
                "can_manage": bool(
                    auth is not None and can_user_manage_device(db, auth, d)
                ),
                "can_reserve": bool(
                    runner_online
                    and not bool(getattr(d, "admin_disabled", False))
                    and (state or "").strip().lower() in DEVICE_STATES_SCHEDULABLE
                    and auth is not None
                    and getattr(auth, "kind", "") == "user"
                    and can_user_use_device(db, auth, d)
                    and not jid
                    and reservation is None
                    and d.id not in active_remote
                ),
                "busy": bool(jid or reservation),
                "busy_kind": busy_kind,
                "busy_job_id": jid,
                "busy_job_name": job_name,
                "busy_job_status": (job.status if job else "") or "",
                "busy_job_project_id": job_project,
                "reservation_id": reservation.id if reservation else None,
                "reservation_user_id": (
                    (reservation.user_id or "") if reservation else ""
                ),
                "reservation_username": res_user,
                "remote_session_active": d.id in active_remote,
                "reservation_reason": res_reason,
                "reservation_purpose": parse_reservation_purpose(res_reason),
                "reservation_expires_at": (
                    reservation.expires_at if reservation else None
                ),
                "reservation_remaining_seconds": (
                    _remaining_seconds(reservation.expires_at, now)
                    if reservation
                    else 0
                ),
                "can_release_reservation": bool(
                    reservation
                    and auth is not None
                    and getattr(auth, "kind", "") == "user"
                    and (
                        reservation.user_id == getattr(auth, "user_id", "")
                        or can_user_manage_device(db, auth, d)
                    )
                ),
                "occupy_summary": build_occupy_summary(
                    busy_kind=busy_kind,
                    busy_job_name=job_name,
                    busy_job_id=jid,
                    busy_job_project_id=job_project,
                    reservation_username=res_user,
                    reservation_reason=res_reason,
                ),
            }
        )
    filtered = _filter_devices_for_auth(db, raw, auth, project_id=project_id)
    return _collapse_devices_by_udid(filtered)


def _normalize_platform_bucket(raw: str) -> str:
    p = (raw or "").strip().lower()
    if p in ("android", "and"):
        return "android"
    if p in ("ios", "iphone", "ipad"):
        return "ios"
    if p in ("web", "browser", "chrome", "desktop"):
        return "web"
    return "other"


def _filter_devices_list(
    devices: list[dict],
    *,
    q: str = "",
    platform: str = "",
    busy: str = "",
) -> list[dict]:
    """面板筛选：平台桶 / 忙闲 / 关键词（在 auth 过滤之后、分页之前）。"""
    query = (q or "").strip().lower()
    plat = (platform or "").strip().lower()
    busy_f = (busy or "").strip().lower()

    out: list[dict] = []
    for d in devices:
        if plat and plat != "all":
            if _normalize_platform_bucket(str(d.get("platform") or "")) != plat:
                continue
        if busy_f == "free" and d.get("busy"):
            continue
        if busy_f == "busy" and not d.get("busy"):
            continue
        if query:
            hay = " ".join(
                str(x)
                for x in (
                    d.get("udid"),
                    d.get("platform"),
                    d.get("name"),
                    d.get("model"),
                    d.get("os_version"),
                    d.get("state"),
                    " ".join(d.get("backends") or []),
                    d.get("runner_id"),
                    d.get("registration_source"),
                    d.get("owner_username"),
                    d.get("reservation_username"),
                    d.get("reservation_reason"),
                    d.get("busy_job_name"),
                    d.get("busy_job_id"),
                )
                if x
            ).lower()
            if query not in hay:
                continue
        out.append(d)
    return out


def visible_tr_device_ids(db: Session, auth=None, *, project_id: str = "") -> set[str]:
    """当前用户在设备板上能看到的设备 id（不分页）。"""
    return {
        str(item.get("id") or "")
        for item in _collect_tr_devices(db, auth=auth, project_id=project_id)
        if str(item.get("id") or "")
    }


def list_tr_devices(
    db: Session,
    auth=None,
    *,
    project_id: str = "",
    page: int = 1,
    page_size: int = 50,
    q: str = "",
    platform: str = "",
    busy: str = "",
) -> tuple[list[dict], int]:
    """仅返回在线 Runner 上的设备（与 IDE 本地池隔离）。

    同 UDID 被多 Runner 挂载时按 primary 折叠为一行，避免看板双行干扰选机。
    ``auth`` 非空时按组织/项目可见性过滤（平台 admin 看全部）。
    返回 (当前页 items, total)。
    """
    filtered = _filter_devices_list(
        _collect_tr_devices(db, auth=auth, project_id=project_id),
        q=q,
        platform=platform,
        busy=busy,
    )
    size = max(1, min(200, int(page_size)))
    pg = max(1, int(page))
    return slice_page(filtered, page=pg, page_size=size)


def _filter_devices_for_auth(
    db: Session, devices: list[dict], auth, *, project_id: str = ""
) -> list[dict]:
    """多组织时按 org / 项目过滤设备列表。

    - 无 auth / 平台 admin / 全局执行 Token：全部
    - 独立 Runner Token：仅本 runner_id
    - 普通用户：本 org 绑定的 Runner，或忙任务所属可见项目；无组织体系时不限制
    """
    if auth is None:
        return devices
    from ....tenancy.projects import is_platform_admin, visible_project_filter

    if is_platform_admin(auth):
        return devices
    if getattr(auth, "kind", "") == "runner":
        rid = (getattr(auth, "runner_id", None) or "").strip()
        if rid:
            return [d for d in devices if (d.get("runner_id") or "") == rid]
        # 全局 MC_API_TOKEN（执行通道）：仍看全部，便于调度诊断
        return devices

    from sqlalchemy import func

    from ....core.models import OrganizationRow, ProjectRow
    from ....tenancy.organizations import member_org_ids, org_member_role
    from ..resources.pools import visible_pool_resource_ids

    user_orgs = member_org_ids(db, auth.user_id)
    ctx_org = (getattr(auth, "org_id", None) or "").strip()
    pid = (project_id or "").strip()
    if pid:
        from ....tenancy.projects import assert_can_access_project

        assert_can_access_project(db, auth, pid)
        project = db_get(db, ProjectRow, pid)
        project_org = (getattr(project, "org_id", None) or "").strip()
        if ctx_org and project_org and ctx_org != project_org:
            raise PermissionError("项目不属于当前组织上下文")
        allowed_orgs = {project_org} if project_org else set()
        visible_projects = {pid}
    else:
        allowed_orgs = {ctx_org} if ctx_org else set(user_orgs)
        visible_projects = visible_project_filter(db, auth) or set()
    manager_orgs = {
        oid
        for oid in allowed_orgs
        if org_member_role(db, auth.user_id, oid) in {"owner", "admin"}
    }
    devices = [
        d
        for d in devices
        if not (
            str(d.get("registration_source") or "platform") == "ide"
            and str(d.get("owner_user_id") or "")
            and str(d.get("owner_user_id") or "") != auth.user_id
        )
    ]
    org_count = int(db.scalar(select(func.count()).select_from(OrganizationRow)) or 0)
    if org_count <= 0:
        return devices
    _, visible_device_ids, pool_active = visible_pool_resource_ids(
        db, auth, project_id=project_id
    )
    if pool_active:
        return [
            d
            for d in devices
            if str(d.get("id") or "") in visible_device_ids
            or str(d.get("runner_org_id") or "") in manager_orgs
        ]

    out: list[dict] = []
    for d in devices:
        r_org = str(d.get("runner_org_id") or "").strip()
        if r_org and r_org in allowed_orgs:
            out.append(d)
            continue
        jpid = str(d.get("busy_job_project_id") or "").strip()
        if jpid and jpid in visible_projects:
            out.append(d)
            continue
    return out


def device_board(
    db: Session,
    auth=None,
    *,
    project_id: str = "",
    page: int = 1,
    page_size: int = 50,
    summary_only: bool = False,
    q: str = "",
    platform: str = "",
    busy: str = "",
) -> dict:
    """设备占用看板：汇总 + 明细（明细可分页；summary_only 时不返回 devices）。"""
    devices = _collect_tr_devices(db, auth=auth, project_id=project_id)
    filtered = _filter_devices_list(devices, q=q, platform=platform, busy=busy)
    by_platform: dict[str, dict[str, int]] = {}
    by_runner: dict[str, dict[str, int]] = {}
    for d in devices:
        plat = str(d.get("platform") or "unknown")
        rid = str(d.get("runner_id") or "unknown")
        by_platform.setdefault(plat, {"total": 0, "busy": 0, "free": 0})
        by_runner.setdefault(rid, {"total": 0, "busy": 0, "free": 0})
        by_platform[plat]["total"] += 1
        by_runner[rid]["total"] += 1
        if d.get("busy"):
            by_platform[plat]["busy"] += 1
            by_runner[rid]["busy"] += 1
        else:
            by_platform[plat]["free"] += 1
            by_runner[rid]["free"] += 1
    busy_n = sum(1 for d in devices if d.get("busy"))
    size = max(1, min(200, int(page_size)))
    pg = max(1, int(page))
    page_items, _ = slice_page(filtered, page=pg, page_size=size)
    visible_devices = [] if summary_only else page_items
    return {
        "summary": {
            "online": len(devices),
            "busy": busy_n,
            "free": len(devices) - busy_n,
            "by_platform": by_platform,
            "by_runner": by_runner,
        },
        "devices": visible_devices,
    }


def _select_target_udid_rows(
    db: Session,
    uid: str,
    *,
    runner_ids: Collection[str] | None = None,
    auth: Any = None,
) -> list[DeviceRow]:
    all_rows = list(
        db.scalars(
            select(DeviceRow)
            .where(DeviceRow.udid == uid)
            .options(selectinload(DeviceRow.runner))
        ).all()
    )
    if not all_rows:
        raise LookupError(msg.DEVICE_NOT_FOUND.format(udid=uid))
    rows = all_rows
    if runner_ids is not None:
        allowed_rids = {str(r).strip() for r in runner_ids if str(r).strip()}
        rows = [d for d in rows if d.runner_id in allowed_rids]
    if auth is not None:
        from ...remote.reservations import can_user_manage_device

        ctx_org = (getattr(auth, "org_id", None) or "").strip()
        if ctx_org:
            rows = [
                d
                for d in rows
                if str(getattr(d.runner, "org_id", "") or "").strip() == ctx_org
            ]
        rows = [d for d in rows if can_user_manage_device(db, auth, d)]
    if not rows:
        raise PermissionError("无权管理该设备")
    return rows


def release_device(
    db: Session,
    udid: str,
    *,
    runner_ids: Collection[str] | None = None,
    auth: Any = None,
) -> dict:
    """强制释放设备占用（admin 运维）。

    会取消目标行上的全部占用任务；claimed/running 的 busy 保留到 Runner complete ACK，
    防止旧进程仍在使用设备时被新任务领取。
    """
    uid = (udid or "").strip()
    if not uid:
        raise ValueError("udid required")
    rows = _select_target_udid_rows(
        db, uid, runner_ids=runner_ids, auth=auth
    )
    scoped = runner_ids is not None or auth is not None
    allowed_rids = {d.runner_id for d in rows} if scoped else None

    busy_job_ids: list[str] = []
    seen_jids: set[str] = set()
    now = utcnow()
    for d in rows:
        raw_jid = (d.busy_job_id or "").strip()
        if raw_jid:
            if raw_jid not in seen_jids:
                seen_jids.add(raw_jid)
                busy_job_ids.append(raw_jid)
        elif d.busy_job_id:
            d.busy_job_id = None
            d.updated_at = now

    cancelled_job_ids: list[str] = []
    any_active = False
    for jid in busy_job_ids:
        job = db_get(db, JobRow, jid)
        job_was_active = False
        if job is not None:
            from ..jobs.lifecycle import cancel_job

            outcome = cancel_job(
                db, jid, reason="cancelled by device release", allow_terminal=True
            )
            if outcome.status == JobStatus.CANCELLED:
                cancelled_job_ids.append(jid)
                job_was_active = not _lock_releasable_cancelled_job(db, job, utcnow())
        if job_was_active:
            any_active = True
        else:
            _clear_device_busy(db, jid, runner_ids=allowed_rids)
            for d in rows:
                if (d.busy_job_id or "").strip() == jid:
                    d.busy_job_id = None
                    d.updated_at = utcnow()

    released_res_count, closed_remote_count = release_device_reservations_and_remote_sessions(
        db, [d.id for d in rows], reason="device_released", now=utcnow()
    )
    for d in rows:
        if d.reservation_id:
            d.reservation_id = None
            d.updated_at = utcnow()

    db.commit()
    warning = ""
    if any_active:
        warning = (
            "cancel signaled; device remains busy until the runner acknowledges completion"
        )
    return {
        "udid": uid,
        "released_job_id": busy_job_ids[0] if busy_job_ids else None,
        "released_job_ids": busy_job_ids,
        "cancelled_job_id": cancelled_job_ids[0] if cancelled_job_ids else None,
        "cancelled_job_ids": cancelled_job_ids,
        "released_reservations": released_res_count,
        "closed_remote_sessions": closed_remote_count,
        "cleared": not any_active,
        "warning": warning,
    }


def release_device_reservations_and_remote_sessions(
    db: Session,
    device_ids: Collection[str],
    *,
    reason: str = "device_released",
    now: datetime | None = None,
) -> tuple[int, int]:
    """释放目标设备行上的活跃人工预占并关闭活跃远控会话（不提交事务）。"""
    from ....core.models import (
        DeviceRemoteParticipantRow,
        DeviceRemoteSessionRow,
        DeviceReservationRow,
    )
    from ...remote import device_log_bus

    dids = [str(did).strip() for did in device_ids if str(did).strip()]
    if not dids:
        return 0, 0
    cur = now or utcnow()
    res_rows = list(
        db.scalars(
            select(DeviceReservationRow).where(
                DeviceReservationRow.device_id.in_(dids),
                DeviceReservationRow.status == "active",
            )
        ).all()
    )
    released_res = 0
    for res_row in res_rows:
        res_row.status = "released"
        res_row.released_at = cur
        released_res += 1

    db.execute(
        update(DeviceRow)
        .where(
            DeviceRow.id.in_(dids),
            DeviceRow.reservation_id.is_not(None),
        )
        .values(reservation_id=None, updated_at=cur)
    )

    remote_rows = list(
        db.scalars(
            select(DeviceRemoteSessionRow).where(
                DeviceRemoteSessionRow.device_id.in_(dids),
                DeviceRemoteSessionRow.status.in_(("pending", "ready", "connected")),
            )
        ).all()
    )
    closed_remote = 0
    closed_session_events: list[tuple[str, str]] = []
    for remote_row in remote_rows:
        remote_row.status = "closed"
        remote_row.closed_at = cur
        remote_row.error_message = remote_row.error_message or reason
        parts = list(
            db.scalars(
                select(DeviceRemoteParticipantRow).where(
                    DeviceRemoteParticipantRow.session_id == remote_row.id,
                    DeviceRemoteParticipantRow.status.in_(("joining", "connected")),
                )
            ).all()
        )
        for part in parts:
            part.status = "left"
            part.left_at = cur
        device_log_bus.drop(remote_row.id)
        closed_session_events.append((str(remote_row.id), str(remote_row.error_message or reason)))
        closed_remote += 1
    if closed_session_events:
        from ...remote.hub import get_remote_socket_hub

        socket_hub = get_remote_socket_hub()
        for sid, close_reason in closed_session_events:
            socket_hub.notify_and_close_session(
                sid,
                {
                    "channel": "event",
                    "type": "event",
                    "name": "session.closed",
                    "request_id": "",
                    "participant_id": "",
                    "payload": {"status": "closed", "reason": close_reason},
                },
            )
    return released_res, closed_remote


def set_device_maintenance(
    db: Session,
    udid: str,
    disabled: bool,
    *,
    release: bool = False,
    runner_ids: Collection[str] | None = None,
    auth: Any = None,
) -> dict:
    """设置/解除管理员维护态（admin 运维）。

    - True=停用：该物理设备不再参与调度（与 Runner 上报的 state 分离，心跳不覆盖）。
    - False=恢复：重新可调度。
    对所有匹配作用域的该 UDID 设备行统一设置（同域多 Runner 同挂载时保持一致）。

    ``release=True`` 且 ``disabled=True`` 时「停用即腾空」：同时中断在跑任务并释放占用
    （复用 release_device 语义）；否则停用不影响正在执行的任务。
    """
    uid = (udid or "").strip()
    if not uid:
        raise ValueError("udid required")
    rows = _select_target_udid_rows(
        db, uid, runner_ids=runner_ids, auth=auth
    )
    now = utcnow()
    for d in rows:
        d.admin_disabled = bool(disabled)
        d.updated_at = now
    released: dict | None = None
    if disabled and release:
        scoped_rids = (
            [d.runner_id for d in rows]
            if (runner_ids is not None or auth is not None)
            else None
        )
        released = release_device(db, uid, runner_ids=scoped_rids)
    else:
        db.commit()
    return {
        "udid": uid,
        "admin_disabled": bool(disabled),
        "affected": len(rows),
        "released": released,
    }


def _clear_device_busy(
    db: Session,
    job_id: str,
    *,
    runner_ids: Collection[str] | None = None,
) -> None:
    stmt = update(DeviceRow).where(DeviceRow.busy_job_id == job_id)
    if runner_ids is not None:
        rids = [str(r).strip() for r in runner_ids if str(r).strip()]
        if not rids:
            return
        stmt = stmt.where(DeviceRow.runner_id.in_(rids))
    db.execute(stmt.values(busy_job_id=None, updated_at=utcnow()))


def _lock_releasable_cancelled_job(db: Session, job: JobRow, now: datetime) -> bool:
    if cancellation_ack_pending(job, now):
        return False
    # Recheck under the job lock in case a valid heartbeat renewed the lease.
    locked = db.execute(
        update(JobRow)
        .where(
            JobRow.id == job.id,
            JobRow.status == JobStatus.CANCELLED.value,
            JobRow.runner_id == job.runner_id,
            JobRow.claimed_at == job.claimed_at,
            or_(
                JobRow.runner_id.is_(None),
                JobRow.runner_id == "",
                JobRow.cancel_ack_at.is_not(None),
                JobRow.updated_at <= cancellation_lease_cutoff(now),
            ),
        )
        .values(claimed_at=JobRow.claimed_at)
        .execution_options(synchronize_session=False)
    )
    return getattr(locked, "rowcount", 0) == 1


def reconcile_orphan_device_busy(db: Session) -> list[str]:
    """清掉「Job 已终态或不存在」仍挂着的 busy_job_id；返回被清理的 UDID。

    不碰 claimed/running 占用；也不改心跳保 busy 的语义。
    """
    terminal = frozenset(
        {
            JobStatus.SUCCEEDED.value,
            JobStatus.FAILED.value,
            JobStatus.CANCELLED.value,
        }
    )
    now = utcnow()
    rows = db.scalars(
        select(DeviceRow)
        .where(DeviceRow.busy_job_id.is_not(None))
        .order_by(DeviceRow.busy_job_id, DeviceRow.id)
    )
    cleared: list[str] = []
    releasable: dict[str, bool] = {}
    for d in rows:
        jid = (d.busy_job_id or "").strip()
        if not jid:
            continue
        if jid not in releasable:
            job = db_get(db, JobRow, jid)
            if job is not None and job.status == JobStatus.CANCELLED.value:
                releasable[jid] = _lock_releasable_cancelled_job(db, job, now)
            else:
                releasable[jid] = job is None or job.status in terminal
        if releasable[jid]:
            result = db.execute(
                update(DeviceRow)
                .where(DeviceRow.id == d.id, DeviceRow.busy_job_id == jid)
                .values(busy_job_id=None, updated_at=now)
            )
            if getattr(result, "rowcount", 0) == 1:
                cleared.append(str(d.udid or ""))
    cleared = [u for u in cleared if u]
    if cleared:
        db.commit()
        try:
            from ....ops import audit as audit_svc

            audit_svc.write_audit(
                db,
                action="device.busy_orphan_clear",
                actor="reconcile",
                actor_kind="system",
                resource_type="device",
                detail=(
                    f"count={len(cleared)};udids={','.join(cleared[:20])}"
                ),
            )
        except BEST_EFFORT_ERRS:
            pass
    return cleared


def _occupy_devices(
    db: Session,
    runner_id: str,
    udids: list[str],
    job_id: str,
    *,
    project_id: str = "",
    job_username: str = "",
) -> None:
    """原子占用：本 Runner 行空闲写入；并拒绝其它 Runner 已 busy / 预占 / 远控 / 在线同挂载。"""
    if not udids:
        return
    now = utcnow()
    # 延迟：reservations → board → scheduling，避免模块顶循环依赖
    from ...remote.reservations import (
        expire_reservations,
        username_can_use_device,
    )
    uname = (job_username or "").strip()
    for uid in sorted({str(u).strip() for u in udids if str(u).strip()}):
        target = db.scalar(
            select(DeviceRow).where(
                DeviceRow.runner_id == runner_id, DeviceRow.udid == uid
            )
        )
        if target is None or not username_can_use_device(db, job_username, target):
            raise RuntimeError(f"device not authorized for job owner: {uid}")
        expire_reservations(db, device_id=target.id, commit=False)
        hold_kind, _, reservation = _active_device_hold(db, target, now=now)
        if hold_kind == "remote":
            raise RuntimeError(f"device has active remote session: {uid}")
        if hold_kind == "reservation":
            res_uname = (getattr(reservation, "username", "") or "").strip()
            if reservation is None or not uname or not res_uname or res_uname != uname:
                raise RuntimeError(f"device reserved by another user: {uid}")
        if project_id:
            if not device_allowed_for_project(db, target, project_id):
                raise RuntimeError(f"device not authorized by resource pool: {uid}")
        if not udid_exclusive_for_runner(db, runner_id, uid, now=now):
            raise RuntimeError(
                f"device contested or busy on another runner: {uid}"
            )
        result = db.execute(
            update(DeviceRow)
            .where(
                DeviceRow.runner_id == runner_id,
                DeviceRow.udid == uid,
                (DeviceRow.busy_job_id.is_(None)) | (DeviceRow.busy_job_id == ""),
                (
                    DeviceRow.reservation_id.is_(None)
                    if reservation is None
                    else (
                        DeviceRow.reservation_id.is_(None)
                        | (DeviceRow.reservation_id == reservation.id)
                    )
                ),
            )
            .values(busy_job_id=job_id, updated_at=now)
        )
        rowcount = int(getattr(result, "rowcount", 0) or 0)
        if rowcount != 1:
            raise RuntimeError(f"device not free or missing on runner: {uid}")


def _devices_busy(db: Session, runner_id: str, udids: list[str]) -> bool:
    """本 Runner 上是否有任一目标 UDID 已被占用。"""
    if not udids:
        return False
    want = set(udids)
    rows = db.scalars(select(DeviceRow).where(DeviceRow.runner_id == runner_id)).all()
    for d in rows:
        if d.udid in want and d.busy_job_id:
            return True
    return False


def _required_backends(platform: str, backend_mode: str) -> set[str] | None:
    """Job 所需后端标签集合；None 表示 auto（仅按平台匹配任意可用后端）。"""
    return required_backends(platform, backend_mode)


def _device_backends_ok(device: DeviceRow, platform: str, backend_mode: str) -> bool:
    """旧 Runner 未上报 backends 时放行；有上报则须与 Job 要求有交集。"""
    return backends_ok(
        device.backends,
        platform=platform or device.platform,
        backend_mode=backend_mode,
    )


def _device_schedulable(
    db: Session, device: DeviceRow, *, job_username: str = ""
) -> bool:
    """可调度：非占用、无活跃远控、未被管理员停用，且健康态为 ready（空态兼容旧数据）。"""
    if (device.busy_job_id or "").strip():
        return False
    if getattr(device, "admin_disabled", False):
        return False
    # 延迟：reservations → board → scheduling，避免模块顶循环依赖
    from ...remote.reservations import username_can_use_device

    if not username_can_use_device(db, job_username, device):
        return False
    hold_kind, _, reservation = _active_device_hold(db, device)
    if hold_kind == "remote":
        return False
    if hold_kind == "reservation":
        uname = (job_username or "").strip()
        res_uname = (getattr(reservation, "username", "") or "").strip()
        if reservation is None or not uname or not res_uname or res_uname != uname:
            return False
    state = (getattr(device, "state", None) or "ready").strip().lower()
    return state in DEVICE_STATES_SCHEDULABLE


def _devices_ready_on_runner(
    db: Session,
    runner_id: str,
    udids: list[str],
    *,
    platform: str = "",
    backend_mode: str = "auto",
    project_id: str = "",
    job_username: str = "",
) -> bool:
    """目标 UDID 必须全部挂在本 Runner、可调度、后端匹配，且全局无其它在线/busy 冲突。

    无 udids 的 Job（任意 Runner 可领）返回 True。
    """
    if not udids:
        return True
    want = set(udids)
    now = utcnow()
    rows = db.scalars(select(DeviceRow).where(DeviceRow.runner_id == runner_id)).all()
    by_udid = {d.udid: d for d in rows}
    for uid in want:
        d = by_udid.get(uid)
        if d is None:
            return False
        if not _device_schedulable(db, d, job_username=job_username):
            return False
        if not _device_backends_ok(d, platform or d.platform, backend_mode):
            return False
        if project_id:
            if not device_allowed_for_project(db, d, project_id):
                return False
        if not udid_exclusive_for_runner(db, runner_id, uid, now=now):
            return False
    return True


def _runner_has_schedulable_device(
    db: Session,
    runner_id: str,
    *,
    platform: str = "",
    backend_mode: str = "auto",
    project_id: str = "",
    job_username: str = "",
) -> bool:
    """无指定 UDID 的 Job：本 Runner 上至少有一台匹配平台/后端且同域无占用的可调度设备。"""
    now = utcnow()
    rows = db.scalars(select(DeviceRow).where(DeviceRow.runner_id == runner_id)).all()
    plat = (platform or "").strip().lower()
    for d in rows:
        if not _device_schedulable(db, d, job_username=job_username):
            continue
        if plat and (d.platform or "").strip().lower() != plat:
            continue
        if not _device_backends_ok(d, plat or d.platform, backend_mode):
            continue
        if project_id:
            if not device_allowed_for_project(db, d, project_id):
                continue
        if not udid_exclusive_for_runner(db, runner_id, d.udid, now=now):
            continue
        return True
    return False


clear_device_busy = _clear_device_busy
occupy_devices = _occupy_devices
devices_ready_on_runner = _devices_ready_on_runner
runner_has_schedulable_device = _runner_has_schedulable_device
