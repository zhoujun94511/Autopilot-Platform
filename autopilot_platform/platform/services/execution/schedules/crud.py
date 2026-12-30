"""平台批跑计划：CRUD + 到期触发创建 Job。"""

from __future__ import annotations

from ....core import api_messages as msg

from datetime import timedelta
import logging

from sqlalchemy import select, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from autopilot_platform.core.schemas import JobCreate, ScheduleCreate, ScheduleOut, ScheduleUpdate
from autopilot_platform.core.job_platforms import apply_deviceless_run_target, is_deviceless_platform

from ....auth import AuthContext, is_platform_admin, runner_scope_allows_project
from autopilot_platform.core.constants import JobStatus
from autopilot_platform.core.schemas import normalize_web_engine
from autopilot_platform.core.webhook_security import validate_webhook_url
from ....core.models import AppBuildRow, ArtifactRow, DeviceRow, JobRow, ProjectRow, ScheduleRow, UserRow, utcnow, db_get, new_id
from ....core.settings import assert_raw_project_dir_allowed
from ....tenancy.projects import assert_can_access_project, assert_can_write_project
from ....authz.acl import (
    assert_can_access_resource,
    resource_visibility_clause,
    runner_scope_project_clause,
)
from ..jobs.creation import create_job
from ...shared.mappers import app_build_fields
from ...shared.pagination import paginate

logger = logging.getLogger(__name__)

_FIRE_ERRS = (
    OSError,
    RuntimeError,
    ValueError,
    TypeError,
    AttributeError,
    LookupError,
    PermissionError,
    SQLAlchemyError,
)


def schedule_to_out(row: ScheduleRow) -> ScheduleOut:
    snap = app_build_fields(row)
    return ScheduleOut(
        id=row.id,
        name=row.name or "Schedule",
        enabled=bool(row.enabled),
        project_dir=row.project_dir or "",
        artifact_id=row.artifact_id,
        app_build_id=getattr(row, "app_build_id", None),
        app_build_name=snap["app_build_name"],
        app_version_name=snap["app_version_name"],
        app_version_code=int(snap["app_version_code"] or 0),
        app_package_id=snap["app_package_id"],
        project_id=row.project_id or "",
        platform=row.platform or "android",
        device_udids=list(row.device_udids or []),
        parallel=bool(row.parallel),
        parallel_workers=int(row.parallel_workers or 0),
        backend_mode=row.backend_mode or "auto",
        web_engine=getattr(row, "web_engine", None) or "selenium",
        wda_bundle=row.wda_bundle or "",
        preferred_runner_id=row.preferred_runner_id,
        webhook_url=row.webhook_url or "",
        delay_sec=int(row.delay_sec or 0),
        interval_sec=int(row.interval_sec or 0),
        repeat=int(row.repeat or 0),
        stop_on_fail=bool(row.stop_on_fail),
        entry_paths=list(getattr(row, "entry_paths", None) or []),
        runs_done=int(row.runs_done or 0),
        next_run_at=row.next_run_at,
        last_job_id=row.last_job_id,
        last_passed=row.last_passed,
        created_by=row.created_by or "",
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


def _should_continue(row: ScheduleRow) -> bool:
    """对齐桌面 should_continue 语义。"""
    runs = int(row.runs_done or 0)
    interval = int(row.interval_sec or 0)
    repeat = int(row.repeat or 0)
    if interval <= 0 and runs >= 1:
        return False
    if 0 < repeat <= runs:
        return False
    if row.stop_on_fail and row.last_passed is False:
        return False
    return True


def _validate_schedule_devices(
    db: Session,
    auth: AuthContext | None,
    device_udids: list[str] | None,
    *,
    platform: str = "android",
) -> None:
    if is_deviceless_platform((platform or "").strip().lower()):
        return
    if auth is None or getattr(auth, "kind", "") != "user" or not device_udids:
        return
    if is_platform_admin(auth):
        return
    from ...remote.policy import can_user_use_device
    from ..devices.board import visible_tr_device_ids

    visible_ids = visible_tr_device_ids(db, auth)
    for raw in set(device_udids or []):
        uid = str(raw or "").strip()
        if not uid:
            continue
        known = list(db.scalars(select(DeviceRow).where(DeviceRow.udid == uid)).all())
        if not any(
            can_user_use_device(db, auth, d) and d.id in visible_ids
            for d in known
        ):
            raise PermissionError(f"无权使用设备: {uid}")


def _execution_target_snapshot(row: ScheduleRow) -> tuple:
    return (
        (row.project_id or "").strip(),
        (row.project_dir or "").strip(),
        (row.artifact_id or "").strip(),
        (getattr(row, "app_build_id", None) or "").strip(),
        tuple(row.device_udids or []),
        (row.preferred_runner_id or "").strip(),
        tuple(getattr(row, "entry_paths", None) or []),
        (row.webhook_url or "").strip(),
    )


def create_schedule(db: Session, body: ScheduleCreate, auth: AuthContext) -> ScheduleOut:
    pid = (body.project_id or "").strip()
    if body.artifact_id:

        art = db_get(db, ArtifactRow, body.artifact_id.strip())
        if art is None:
            raise LookupError(msg.ARTIFACT_NOT_FOUND_ID.format(artifact_id=body.artifact_id))
        assert_can_access_resource(
            db,
            auth,
            resource_type="artifact",
            resource_id=str(art.id),
            project_id=str(art.project_id or ""),
            owner_username=str(art.uploaded_by or ""),
        )
        art_pid = str(art.project_id or "").strip()
        if pid and art_pid and art_pid != pid:
            raise PermissionError(f"制品属于项目 {art_pid}，不能跨项目关联到项目 {pid}")
        if not pid and art.project_id:
            pid = str(art.project_id)

    app_build_id = (body.app_build_id or "").strip() or None
    if app_build_id:

        build = db_get(db, AppBuildRow, app_build_id)
        if build is None:
            raise LookupError(msg.APP_BUILD_NOT_FOUND_ID.format(app_build_id=app_build_id))
        assert_can_access_resource(
            db,
            auth,
            resource_type="app_build",
            resource_id=str(build.id),
            project_id=str(build.project_id or ""),
            owner_username=str(build.uploaded_by or ""),
        )
        build_pid = str(build.project_id or "").strip()
        if pid and build_pid and build_pid != pid:
            raise PermissionError(f"安装包属于项目 {build_pid}，不能跨项目关联到项目 {pid}")
        if not pid and build.project_id:
            pid = str(build.project_id)

    assert_can_write_project(db, auth, pid)
    raw_project_dir = (body.project_dir or "").strip()
    clean_artifact_id = (body.artifact_id or "").strip() or None
    if not clean_artifact_id and raw_project_dir:
        assert_raw_project_dir_allowed(auth)
    _validate_schedule_devices(
        db,
        auth,
        list(body.device_udids or []),
        platform=body.platform or "android",
    )

    now = utcnow()
    delay = max(0, int(body.delay_sec or 0))

    safe_webhook = validate_webhook_url((body.webhook_url or "").strip(), resolve=False)
    row = ScheduleRow(
        id=new_id(),
        name=(body.name or "Schedule").strip() or "Schedule",
        enabled=bool(body.enabled),
        project_dir=raw_project_dir,
        artifact_id=clean_artifact_id,
        app_build_id=app_build_id,
        project_id=pid,
        platform=body.platform or "android",
        parallel=bool(body.parallel),
        parallel_workers=int(body.parallel_workers or 0),
        backend_mode=body.backend_mode or "auto",
        web_engine=body.web_engine or "selenium",
        wda_bundle=body.wda_bundle or "",
        preferred_runner_id=body.preferred_runner_id,
        webhook_url=safe_webhook,
        delay_sec=delay,
        interval_sec=max(0, int(body.interval_sec or 0)),
        repeat=max(0, int(body.repeat if body.repeat is not None else 1)),
        stop_on_fail=bool(body.stop_on_fail),
        runs_done=0,
        next_run_at=now + timedelta(seconds=delay) if body.enabled else None,
        creator_user_id=auth.user_id,
        created_by=auth.username if auth.kind == "user" else auth.kind,
        created_at=now,
        updated_at=now,
    )
    if auth.kind != "user" or not auth.user_id or not (auth.username or "").strip():
        raise PermissionError(msg.SCHEDULE_CREATOR_UNAVAILABLE)
    row.device_udids = list(body.device_udids or [])
    row.entry_paths = list(body.entry_paths or [])
    apply_deviceless_run_target(row)
    db.add(row)
    db.commit()
    db.refresh(row)
    return schedule_to_out(row)


def list_schedules(
    db: Session,
    auth: AuthContext,
    *,
    project_id: str = "",
    page: int = 1,
    page_size: int = 50,
) -> tuple[list[ScheduleOut], int]:

    q = select(ScheduleRow).order_by(ScheduleRow.created_at.desc())
    pid = (project_id or "").strip()
    org_id = (auth.org_id or "").strip()
    if org_id:
        q = q.where(
            ScheduleRow.project_id.in_(select(ProjectRow.id).where(ProjectRow.org_id == org_id))
        )
    size = max(1, min(200, int(page_size)))
    pg = max(1, int(page))
    scoped_principal = auth.kind != "user" and not is_platform_admin(auth)
    runner_org = org_id or (getattr(auth, "token_org_id", "") or "").strip()
    runner_projects = tuple(getattr(auth, "project_ids", ()) or ())
    tok_proj = (getattr(auth, "token_project_id", "") or "").strip()
    if tok_proj:
        runner_projects = (*runner_projects, tok_proj)
    if scoped_principal and not runner_org and not runner_projects:
        # Runner/API token without org/project scope must not enumerate tenants.
        return [], 0
    if pid:
        assert_can_access_project(db, auth, pid)
        if scoped_principal and not runner_scope_allows_project(
            db, org_id=runner_org, project_ids=runner_projects, job_project_id=pid
        ):
            return [], 0
        q = q.where(ScheduleRow.project_id == pid)
        rows, total = paginate(db, q, page=pg, page_size=size)
        return [schedule_to_out(r) for r in rows], total
    if scoped_principal:
        scope_clause = runner_scope_project_clause(
            ScheduleRow.project_id,
            org_id=runner_org,
            project_ids=runner_projects,
        )
        if scope_clause is not None:
            q = q.where(scope_clause)
    else:
        vis = resource_visibility_clause(
            db,
            auth,
            resource_type="schedule",
            id_col=ScheduleRow.id,
            project_id_col=ScheduleRow.project_id,
        )
        if vis is not None:
            q = q.where(vis)
    rows, total = paginate(db, q, page=pg, page_size=size)
    return [schedule_to_out(r) for r in rows], total


def get_schedule(db: Session, schedule_id: str, auth: AuthContext) -> ScheduleOut:
    row = db_get(db, ScheduleRow, schedule_id)
    if row is None:
        raise LookupError(msg.SCHEDULE_NOT_FOUND)
    assert_can_access_resource(
        db,
        auth,
        resource_type="schedule",
        resource_id=str(row.id),
        project_id=str(row.project_id or ""),
        owner_username=str(row.created_by or ""),
    )
    return schedule_to_out(row)


def update_schedule(
    db: Session, schedule_id: str, body: ScheduleUpdate, auth: AuthContext
) -> ScheduleOut:
    row = db_get(db, ScheduleRow, schedule_id)
    if row is None:
        raise LookupError(msg.SCHEDULE_NOT_FOUND)
    assert_can_access_resource(
        db,
        auth,
        resource_type="schedule",
        resource_id=str(row.id),
        project_id=str(row.project_id or ""),
        owner_username=str(row.created_by or ""),
        need_write=True,
    )
    before_target = _execution_target_snapshot(row)
    target_fields_touched = bool(
        body.model_fields_set
        & {
            "project_id",
            "project_dir",
            "artifact_id",
            "app_build_id",
            "device_udids",
            "preferred_runner_id",
            "entry_paths",
            "webhook_url",
        }
    )
    if body.name is not None:
        row.name = body.name.strip() or row.name
    if body.webhook_url is not None:

        row.webhook_url = validate_webhook_url(body.webhook_url.strip(), resolve=False)
    if "preferred_runner_id" in body.model_fields_set:
        row.preferred_runner_id = body.preferred_runner_id or None
    if body.platform is not None:
        row.platform = (body.platform or "android").strip() or "android"
    if body.device_udids is not None:
        _validate_schedule_devices(
            db,
            auth,
            list(body.device_udids),
            platform=str(row.platform or "android"),
        )
        row.device_udids = list(body.device_udids)
    if body.entry_paths is not None:
        row.entry_paths = list(body.entry_paths)
    if body.delay_sec is not None:
        row.delay_sec = int(body.delay_sec)
    if body.interval_sec is not None:
        row.interval_sec = int(body.interval_sec)
    if body.repeat is not None:
        row.repeat = int(body.repeat)
    if body.stop_on_fail is not None:
        row.stop_on_fail = bool(body.stop_on_fail)
    if body.parallel is not None:
        row.parallel = bool(body.parallel)
    if body.parallel_workers is not None:
        row.parallel_workers = int(body.parallel_workers or 0)
    if body.backend_mode is not None:
        row.backend_mode = (body.backend_mode or "auto").strip() or "auto"
    if body.web_engine is not None:

        platform = str(row.platform or "android")
        row.web_engine = normalize_web_engine(body.web_engine, platform)
    if body.wda_bundle is not None:
        row.wda_bundle = body.wda_bundle or ""
    if body.project_dir is not None:
        row.project_dir = (body.project_dir or "").strip()

    pid = row.project_id or ""
    if body.project_id is not None:
        pid = (body.project_id or "").strip()
        assert_can_write_project(db, auth, pid)
        row.project_id = pid

    if "artifact_id" in body.model_fields_set:
        aid = (body.artifact_id or "").strip() or None
        if aid:

            art = db_get(db, ArtifactRow, aid)
            if art is None:
                raise LookupError(msg.ARTIFACT_NOT_FOUND_ID.format(artifact_id=aid))
            assert_can_access_resource(
                db,
                auth,
                resource_type="artifact",
                resource_id=str(art.id),
                project_id=str(art.project_id or ""),
                owner_username=str(art.uploaded_by or ""),
            )
            art_pid = str(art.project_id or "").strip()
            if pid and art_pid and art_pid != pid:
                raise PermissionError(f"制品属于项目 {art_pid}，不能跨项目关联到项目 {pid}")
            if not pid and art.project_id:
                pid = str(art.project_id)
                assert_can_write_project(db, auth, pid)
                row.project_id = pid
        row.artifact_id = aid

    if "app_build_id" in body.model_fields_set:
        bid = (body.app_build_id or "").strip() or None
        if bid:

            build = db_get(db, AppBuildRow, bid)
            if build is None:
                raise LookupError(msg.APP_BUILD_NOT_FOUND_ID.format(app_build_id=bid))
            assert_can_access_resource(
                db,
                auth,
                resource_type="app_build",
                resource_id=str(build.id),
                project_id=str(build.project_id or ""),
                owner_username=str(build.uploaded_by or ""),
            )
            build_pid = str(build.project_id or "").strip()
            if pid and build_pid and build_pid != pid:
                raise PermissionError(f"安装包属于项目 {build_pid}，不能跨项目关联到项目 {pid}")
            if not pid and build.project_id:
                pid = str(build.project_id)
                assert_can_write_project(db, auth, pid)
                row.project_id = pid
        row.app_build_id = bid

    if pid and row.artifact_id and "artifact_id" not in body.model_fields_set:
        existing_art = db_get(db, ArtifactRow, str(row.artifact_id))
        existing_art_pid = str(existing_art.project_id or "").strip() if existing_art else ""
        if existing_art_pid and existing_art_pid != pid:
            raise PermissionError(f"制品属于项目 {existing_art_pid}，不能跨项目关联到项目 {pid}")
    if pid and getattr(row, "app_build_id", None) and "app_build_id" not in body.model_fields_set:
        existing_build = db_get(db, AppBuildRow, str(row.app_build_id))
        existing_build_pid = str(existing_build.project_id or "").strip() if existing_build else ""
        if existing_build_pid and existing_build_pid != pid:
            raise PermissionError(f"安装包属于项目 {existing_build_pid}，不能跨项目关联到项目 {pid}")

    apply_deviceless_run_target(row)

    # 源字段变更后仍须保留可用源
    if not (row.project_dir or "").strip() and not (row.artifact_id or "").strip():
        raise ValueError(msg.SCHEDULE_SOURCE_REQUIRED)
    if not (row.artifact_id or "").strip() and (row.project_dir or "").strip():
        if "project_dir" in body.model_fields_set or "artifact_id" in body.model_fields_set:
            assert_raw_project_dir_allowed(auth)

    after_target = _execution_target_snapshot(row)
    if target_fields_touched and after_target != before_target:
        if auth.kind != "user" or not auth.user_id or not (auth.username or "").strip():
            raise PermissionError(msg.SCHEDULE_CREATOR_UNAVAILABLE)
        row.creator_user_id = auth.user_id
        row.created_by = auth.username

    if body.enabled is not None:
        was = bool(row.enabled)
        row.enabled = bool(body.enabled)
        if row.enabled and not was:
            _auth_for_schedule_creator(db, row)
            repeat_n = int(row.repeat or 0)
            runs_n = int(row.runs_done or 0)
            interval_n = int(row.interval_sec or 0)
            if (0 < repeat_n <= runs_n) or (interval_n <= 0 and runs_n >= 1):
                row.runs_done = 0
            # 重新启用：从现在 + delay 起算
            row.next_run_at = utcnow() + timedelta(seconds=max(0, int(row.delay_sec or 0)))
            if row.stop_on_fail:
                row.last_passed = None
        if not row.enabled:
            row.next_run_at = None
    row.updated_at = utcnow()
    db.commit()
    db.refresh(row)
    return schedule_to_out(row)


def delete_schedule(db: Session, schedule_id: str, auth: AuthContext) -> None:
    row = db_get(db, ScheduleRow, schedule_id)
    if row is None:
        raise LookupError(msg.SCHEDULE_NOT_FOUND)
    assert_can_access_resource(
        db,
        auth,
        resource_type="schedule",
        resource_id=str(row.id),
        project_id=str(row.project_id or ""),
        owner_username=str(row.created_by or ""),
        need_write=True,
    )
    db.delete(row)
    db.commit()


def _auth_for_schedule_creator(db: Session, row: ScheduleRow) -> AuthContext:
    """用计划创建者身份建 Job，以便校验收录制品/应用 ACL。"""

    if not row.creator_user_id:
        raise PermissionError(msg.SCHEDULE_CREATOR_UNAVAILABLE)
    user = db_get(db, UserRow, row.creator_user_id)
    if user is None or bool(user.disabled):
        raise PermissionError(msg.SCHEDULE_CREATOR_UNAVAILABLE)
    return AuthContext(
        kind="user",
        username=str(user.username),
        user_id=str(user.id),
        role=str(user.role or "operator"),
    )


def _fire_once(db: Session, row: ScheduleRow) -> str:
    """创建一次 Job 并推进计划状态；返回 job_id。"""
    body = JobCreate(
        name=f"{row.name}#{int(row.runs_done or 0) + 1}",
        project_dir=row.project_dir or "",
        artifact_id=row.artifact_id,
        app_build_id=getattr(row, "app_build_id", None),
        project_id=row.project_id or "",
        platform=row.platform or "android",
        device_udids=list(row.device_udids or []),
        entry_paths=list(getattr(row, "entry_paths", None) or []),
        parallel=bool(row.parallel),
        parallel_workers=int(row.parallel_workers or 0),
        backend_mode=row.backend_mode or "auto",
        web_engine=getattr(row, "web_engine", None) or "selenium",
        wda_bundle=row.wda_bundle or "",
        preferred_runner_id=row.preferred_runner_id,
        webhook_url=row.webhook_url or "",
    )
    auth = _auth_for_schedule_creator(db, row)
    job = create_job(
        db,
        body,
        auth=auth,
        created_by=auth.username,
        commit=False,
    )
    row.runs_done = int(row.runs_done or 0) + 1
    row.last_job_id = job.id
    row.last_passed = None
    row.updated_at = utcnow()
    # 次数已达上限则停；周期下一次时间留给「上一拍结束后」或 interval 到期
    repeat_n = int(row.repeat or 0)
    runs_n = int(row.runs_done or 0)
    if 0 < repeat_n <= runs_n:
        row.enabled = False
        row.next_run_at = None
    elif int(row.interval_sec or 0) <= 0:
        row.enabled = False
        row.next_run_at = None
    elif not row.enabled:
        row.next_run_at = None
    else:
        row.next_run_at = utcnow() + timedelta(seconds=int(row.interval_sec))
    db.commit()
    return job.id


def run_schedule_now(db: Session, schedule_id: str, auth: AuthContext) -> ScheduleOut:
    row = db_get(db, ScheduleRow, schedule_id)
    if row is None:
        raise LookupError(msg.SCHEDULE_NOT_FOUND)
    assert_can_access_resource(
        db,
        auth,
        resource_type="schedule",
        resource_id=str(row.id),
        project_id=str(row.project_id or ""),
        owner_username=str(row.created_by or ""),
        need_write=True,
    )
    if not _claim_schedule_fire(db, row, utcnow(), manual=True):
        db.rollback()
        raise ValueError(msg.SCHEDULE_FIRE_CONFLICT)
    if _has_active_run(db, row):
        db.rollback()
        raise ValueError(msg.SCHEDULE_RUN_ACTIVE)
    _fire_once(db, row)
    db.refresh(row)
    return schedule_to_out(row)


def _claim_schedule_fire(db: Session, row: ScheduleRow, now, *, manual: bool = False) -> bool:
    """Hold the schedule write lock until the job and schedule commit together."""
    predicates = [
        ScheduleRow.id == row.id,
        ScheduleRow.runs_done == row.runs_done,
        ScheduleRow.updated_at == row.updated_at,
    ]
    if not manual:
        predicates.extend((ScheduleRow.enabled.is_(True), ScheduleRow.next_run_at <= now))
    result = db.execute(
        update(ScheduleRow)
        .where(*predicates)
        .values(updated_at=now)
        .execution_options(synchronize_session=False)
    )
    if int(getattr(result, "rowcount", 0) or 0) != 1:
        return False
    db.refresh(row)
    return True


def _has_active_run(db: Session, row: ScheduleRow) -> bool:
    previous = db_get(db, JobRow, row.last_job_id) if row.last_job_id else None
    return previous is not None and previous.status in (
        JobStatus.PENDING.value, JobStatus.CLAIMED.value, JobStatus.RUNNING.value,
    )


def tick_due_schedules(db: Session, *, now=None) -> list[str]:
    """扫描到期计划并触发；返回创建的 job_id 列表。"""

    now = now or utcnow()
    rows = list(
        db.scalars(
            select(ScheduleRow).where(
                ScheduleRow.enabled.is_(True),
                ScheduleRow.next_run_at.is_not(None),
                ScheduleRow.next_run_at <= now,
            )
        ).all()
    )
    job_ids: list[str] = []
    for row in rows:
        schedule_id = row.id
        try:
            if not _claim_schedule_fire(db, row, now):
                db.rollback()
                continue
            if not _should_continue(row):
                row.enabled = False
                row.next_run_at = None
                row.updated_at = now
                db.commit()
                continue
            if _has_active_run(db, row):
                # 上一拍未结束：延后，避免重叠
                row.next_run_at = now + timedelta(seconds=max(5, int(row.interval_sec or 5)))
                row.updated_at = now
                db.commit()
                continue
            jid = _fire_once(db, row)
            job_ids.append(jid)
        except PermissionError as exc:
            db.rollback()
            logger.warning(
                "Disabling schedule %s because creator lost permission: %s",
                schedule_id,
                exc,
            )
            db.execute(
                update(ScheduleRow)
                .where(
                    ScheduleRow.id == schedule_id,
                    ScheduleRow.enabled.is_(True),
                    ScheduleRow.next_run_at <= now,
                )
                .values(enabled=False, next_run_at=None, updated_at=utcnow())
            )
            db.commit()
        except _FIRE_ERRS:
            db.rollback()
            db.execute(
                update(ScheduleRow)
                .where(
                    ScheduleRow.id == schedule_id,
                    ScheduleRow.enabled.is_(True),
                    ScheduleRow.next_run_at <= now,
                )
                .values(next_run_at=now + timedelta(seconds=60), updated_at=utcnow())
            )
            db.commit()
    return job_ids


def on_job_finished(
    db: Session, job_id: str, *, passed: bool | None, commit: bool = True
) -> None:
    """任务终态回调：更新引用该 job 的计划的 last_passed，并可能停计。"""
    rows = list(
        db.scalars(
            select(ScheduleRow).where(ScheduleRow.last_job_id == job_id).with_for_update()
        ).all()
    )
    if not rows:
        return
    for row in rows:
        row.last_passed = passed
        row.updated_at = utcnow()
        if row.stop_on_fail and passed is False:
            row.enabled = False
            row.next_run_at = None
        elif row.enabled and not _should_continue(row):
            row.enabled = False
            row.next_run_at = None
    if commit:
        db.commit()
