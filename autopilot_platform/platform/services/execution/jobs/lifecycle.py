"""任务领取、完成、日志与回收。"""

from __future__ import annotations

from collections import OrderedDict
from datetime import datetime, timedelta
import json as _json
import re as _re
import threading
import time

from ....core import api_messages as msg

from sqlalchemy import and_, or_, select, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from autopilot_platform.core.webhook_security import validate_webhook_url
from autopilot_platform.core.constants import JOB_LEASE_HEARTBEAT_CAPABILITY, JobStatus
from autopilot_platform.core.job_platforms import (
    apply_deviceless_run_target,
    is_deviceless_platform,
    is_web_platform,
)
from autopilot_platform.core.schemas import JobCreate, JobOut, JobResultIn

from ....core.models import AppBuildRow, ArtifactRow, DeviceRow, JobRow, ProjectRow, ReportRow, RunnerRow, utcnow, db_get, new_id
from ....core.db import session_factory
from ....auth import runner_scope_allows_project
from ....authz.acl import (
    assert_can_access_resource,
    can_access_resource,
    resource_visibility_clause,
    runner_scope_project_clause,
)
from ....core.metrics import note_job_terminal, note_stale_reclaimed
from ....core.settings import (
    alert_on_failed,
    alert_on_stale,
    assert_raw_project_dir_allowed,
    claim_scan_limit,
    enforce_runtime_version,
    require_artifact_manifest,
    job_log_retention_days,
    job_max_reclaim_retries,
    job_stale_sec,
    require_job_devices,
)
from ....tenancy.projects import (
    assert_can_access_project,
    assert_can_write_project,
    is_platform_admin,
)
from .log_window import job_log_path
from ...reports.storage import apply_version_snapshot, finalize_report_result, invalidate_requeued_report
from ...shared import BEST_EFFORT_ERRS as _BEST_EFFORT_ERRS, is_online, job_to_out
from ..devices.scheduling import (
    clear_device_busy,
    devices_ready_on_runner,
    occupy_devices,
    runner_has_schedulable_device,
    reconcile_orphan_device_busy,
)
from ..resources.pools import runner_allowed_for_job
from ..job_claims import (
    cancellation_lease_cutoff,
    lock_job_upload_claim,
    lock_runner_for_execution,
    require_job_claim_generation,
)
from ...shared.pagination import paginate

# claim 占用设备失败需回退 pending（含 ORM 层错误）
_CLAIM_ROLLBACK_ERRS = (*_BEST_EFFORT_ERRS, SQLAlchemyError)
_CLAIM_ACTIVE = (JobStatus.CLAIMED.value, JobStatus.RUNNING.value)

_DEP_BAD = frozenset(
    {
        JobStatus.FAILED.value,
        JobStatus.CANCELLED.value,
    }
)


def _normalize_depends_on(raw: list[str] | None) -> list[str]:
    ids: list[str] = []
    seen: set[str] = set()
    for x in raw or []:
        s = str(x or "").strip()
        if s and s not in seen:
            seen.add(s)
            ids.append(s)
    return ids


def _job_create_warnings(db: Session, row: JobRow) -> list[str]:
    """移动任务未绑应用资源 / 平台不一致：软提示，不阻断入队。"""
    warns: list[str] = []
    plat = str(row.platform or "").strip().lower()
    if is_deviceless_platform(plat):
        return warns
    bid = str(getattr(row, "app_build_id", None) or "").strip()
    if plat in ("android", "ios") and not bid:
        warns.append(msg.JOB_APP_BUILD_OPTIONAL_WARN)
    if bid:
        build = db_get(db, AppBuildRow, bid)
        bplat = str(getattr(build, "platform", "") or "").strip().lower() if build else ""
        if bplat and plat in ("android", "ios") and bplat != plat:
            warns.append(
                msg.JOB_APP_BUILD_PLATFORM_MISMATCH.format(
                    app_platform=bplat, job_platform=plat
                )
            )
        bpid = str(getattr(build, "project_id", "") or "").strip() if build else ""
        jpid = str(row.project_id or "").strip()
        if bpid and jpid and bpid != jpid:
            warns.append(
                msg.JOB_APP_BUILD_PROJECT_MISMATCH.format(
                    app_project=bpid, job_project=jpid
                )
            )
    return warns


def _retry_descendants(
    db: Session,
    root_job_id: str,
    *,
    project_id: str = "",
) -> list[JobRow]:
    """沿 parent_job_id 查找某任务的全部重试后代（按 created_at 升序）。"""
    start = (root_job_id or "").strip()
    if not start:
        return []
    pid = (project_id or "").strip()
    frontier = [start]
    visited: set[str] = {start}
    found: list[JobRow] = []
    while frontier:
        q = select(JobRow).where(JobRow.parent_job_id.in_(frontier))
        if pid:
            q = q.where(JobRow.project_id == pid)
        children = list(db.scalars(q).all())
        frontier = []
        for child in children:
            cid = str(child.id)
            if cid in visited:
                continue
            visited.add(cid)
            found.append(child)
            frontier.append(cid)
    found.sort(key=lambda r: (r.created_at, str(r.id)))
    return found


def _deps_claim_gate(
    db: Session, dep_ids: list[str], project_id: str
) -> tuple[str, str]:
    """依赖门禁：ready | waiting | blocked。

    blocked 时第二项为失败原因文案（含前置 id）。
    若原前置失败/取消，但存在更新的重试后代（parent_job_id 链），按最新重试后代状态判定。
    """
    active_statuses = {
        JobStatus.PENDING.value,
        JobStatus.CLAIMED.value,
        JobStatus.RUNNING.value,
    }
    for dep_id in dep_ids:
        dep = db_get(db, JobRow, dep_id)
        if dep is None or not project_id or dep.project_id != project_id:
            return "blocked", msg.JOB_DEPENDENCY_NOT_FOUND.format(job_id=dep_id)
        st = str(dep.status or "")
        if st in _DEP_BAD:
            descendants = _retry_descendants(db, dep_id, project_id=project_id)
            if any(str(d.status or "") in active_statuses for d in descendants):
                return "waiting", ""
            if descendants and str(descendants[-1].status or "") == JobStatus.SUCCEEDED.value:
                continue
            eff = descendants[-1] if descendants else dep
            return "blocked", msg.JOB_DEPENDENCY_FAILED.format(
                job_id=eff.id, status=str(eff.status or st)
            )
        if st != JobStatus.SUCCEEDED.value:
            return "waiting", ""
    return "ready", ""


def _retry_ancestors(
    db: Session,
    job_row: JobRow,
) -> set[str]:
    """沿 parent_job_id 向上收集自身及全部重试祖先 id（反向匹配 _retry_descendants）。"""
    out: set[str] = {str(job_row.id)}
    cur = str(getattr(job_row, "parent_job_id", None) or "").strip()
    while cur and cur not in out:
        out.add(cur)
        parent = db_get(db, JobRow, cur)
        if parent is None or parent.project_id != job_row.project_id:
            break
        cur = str(getattr(parent, "parent_job_id", None) or "").strip()
    return out


def _emit_job_failed_side_effects(
    out: JobOut,
    row: JobRow | None = None,
    *,
    webhook_url: str = "",
    report: dict | None = None,
) -> None:
    effective_url = (
        webhook_url
        or (str(getattr(row, "webhook_url", "") or "") if row is not None else "")
        or str(getattr(out, "webhook_url", "") or "")
    )
    try:
        _fire_job_webhook_url("job.failed", out, webhook_url=effective_url, report=report)
    except (*_BEST_EFFORT_ERRS, SQLAlchemyError):
        pass
    try:
        note_job_terminal(JobStatus.FAILED.value)
    except _BEST_EFFORT_ERRS:
        pass
    try:
        from ....ops.notify import notify_alert

        if alert_on_failed():
            notify_alert(
                "job.failed",
                summary=f"任务失败: {out.name or out.id}",
                detail={"job": out.model_dump(mode="json"), "report": report},
            )
    except (*_BEST_EFFORT_ERRS, SQLAlchemyError):
        pass


def _emit_cascaded_failed_side_effects(
    notifications: list[tuple[JobOut, str]],
) -> None:
    for j_out, hook_url in notifications:
        try:
            _emit_job_failed_side_effects(j_out, webhook_url=hook_url)
        except (*_BEST_EFFORT_ERRS, SQLAlchemyError):
            pass


def _fail_pending_dependents(
    db: Session, terminal_job_id: str
) -> list[tuple[JobOut, str]]:
    """前置失败/取消时，将仍 pending 且依赖它（或其重试祖先链）的任务级联标失败。

    仅在当前事务中更新状态并收集待发通知，调用方须在 ``db.commit()`` 之后
    再调用 ``_emit_cascaded_failed_side_effects``，避免在 SQLite 写事务未提交时
    开启第二条写连接写 Webhook Outbox。
    """
    queue = [str(terminal_job_id)]
    seen: set[str] = set()
    cascaded: list[JobRow] = []
    while queue:
        cur = queue.pop(0)
        if cur in seen:
            continue
        seen.add(cur)
        cur_row = db_get(db, JobRow, cur)
        if cur_row is None or not cur_row.project_id:
            continue
        cur_status = str(cur_row.status or JobStatus.FAILED.value)
        match_ids = _retry_ancestors(db, cur_row)
        # 若某依赖项有重试后代，也把根任务的全部 _retry_descendants 纳入关联匹配
        for root_id in list(match_ids):
            for desc in _retry_descendants(db, root_id, project_id=str(cur_row.project_id)):
                match_ids.add(str(desc.id))
        pending = list(
            db.scalars(
                select(JobRow).where(
                    JobRow.status == JobStatus.PENDING.value,
                    JobRow.project_id == cur_row.project_id,
                )
            ).all()
        )
        for j in pending:
            deps = list(getattr(j, "depends_on", None) or [])
            if not deps or not (match_ids & set(deps)):
                continue
            gate, reason = _deps_claim_gate(db, deps, str(cur_row.project_id))
            if gate != "blocked":
                continue
            j.status = JobStatus.FAILED.value
            j.error = reason or msg.JOB_DEPENDENCY_FAILED.format(
                job_id=cur, status=cur_status
            )
            j.updated_at = utcnow()
            cascaded.append(j)
            queue.append(str(j.id))
    notifications: list[tuple[JobOut, str]] = []
    if cascaded:
        db.flush()
        for j in cascaded:
            try:
                j_out = job_to_out(j)
            except (*_BEST_EFFORT_ERRS, SQLAlchemyError):
                j_out = JobOut(
                    id=str(j.id),
                    name=str(j.name or "Suite"),
                    status=JobStatus.FAILED,
                    project_dir=str(j.project_dir or ""),
                    project_id=str(j.project_id or ""),
                    platform=str(j.platform or "android"),
                    error=j.error,
                    webhook_url=str(j.webhook_url or ""),
                    depends_on=list(getattr(j, "depends_on", None) or []),
                )
            notifications.append((j_out, str(j.webhook_url or "")))
    return notifications


def create_job(
    db: Session,
    body: JobCreate,
    auth=None,
    *,
    created_by: str | None = None,
    design_case_revisions: dict[str, str] | None = None,
    commit: bool = True,
) -> JobOut:
    # 执行节点只领任务，不创建任务（运维 Token / 用户 JWT 可创建）
    if auth is not None and getattr(auth, "kind", "") == "runner":
        if not is_platform_admin(auth):
            raise PermissionError(msg.JOB_RUNNER_TOKEN_CANNOT_CREATE)

    artifact_id = (body.artifact_id or "").strip() or None
    app_build_id = (body.app_build_id or "").strip() or None
    project_dir = (body.project_dir or "").strip()
    project_id = (body.project_id or "").strip()

    if not artifact_id and project_dir:
        assert_raw_project_dir_allowed(auth)

    plat = (body.platform or "").strip().lower()

    # web / http 没有 UDID 概念；强制设备仅约束 android/ios
    if require_job_devices() and not is_deviceless_platform(plat) and not list(body.device_udids or []):
        raise ValueError(msg.JOB_DEVICES_REQUIRED)
    if auth is not None and getattr(auth, "kind", "") == "user":
        # 延迟：仅用户 JWT 绑设备时校验远程设备 ACL，并与设备板可见范围一致。
        from ...remote.policy import can_user_use_device
        from ..devices.board import visible_tr_device_ids

        visible_ids = visible_tr_device_ids(db, auth)
        for raw in set(body.device_udids or []):
            uid = str(raw or "").strip()
            if not uid:
                continue
            known = list(
                db.scalars(select(DeviceRow).where(DeviceRow.udid == uid)).all()
            )
            if not any(
                can_user_use_device(db, auth, d) and d.id in visible_ids
                for d in known
            ):
                raise PermissionError(f"无权使用设备: {uid}")
    if artifact_id:

        art = db_get(db, ArtifactRow, artifact_id)
        if art is None:
            raise LookupError(msg.ARTIFACT_NOT_FOUND_ID.format(artifact_id=artifact_id))
        if auth is not None:
            assert_can_access_resource(
                db,
                auth,
                resource_type="artifact",
                resource_id=str(art.id),
                project_id=str(art.project_id or ""),
                owner_username=str(art.uploaded_by or ""),
            )
        art_pid = str(art.project_id or "").strip()
        if project_id and art_pid and art_pid != project_id:
            raise PermissionError(f"制品属于项目 {art_pid}，不能跨项目提交到项目 {project_id}")
        if not project_dir:
            current_extract = (art.extract_path or "").strip()
            stored_uri = (art.stored_path or "").strip()
            if stored_uri:
                try:
                    from ....artifacts.storage import get_artifact_store

                    materialized = get_artifact_store().ensure_extracted(
                        str(art.id), stored_uri, current_extract
                    )
                    if materialized:
                        project_dir = materialized
                        if art.extract_path != materialized:
                            art.extract_path = materialized
                except (FileNotFoundError, OSError, ValueError, RuntimeError):
                    if current_extract:
                        project_dir = current_extract
            elif current_extract:
                project_dir = current_extract
        if not project_id and art.project_id:
            project_id = str(art.project_id)
        # 执行核版本契约：manifest.required_runtime_version vs ap.__version__
        try:
            # 延迟：制品运行时契约只在有 artifact 时校验
            from ....ops.runtime_compat import check_artifact_runtime

            notes_raw = getattr(art, "manifest_notes_json", None) or ""
            notes = _json.loads(notes_raw) if notes_raw else {}
            required = ""
            if isinstance(notes, dict):
                required = str(notes.get("required_runtime_version") or "").strip()
            if required:
                check_artifact_runtime(
                    required_runtime_version=required,
                    enforce=enforce_runtime_version(),
                )
        except ValueError:
            raise
        except (OSError, RuntimeError, TypeError, AttributeError, ImportError):
            pass
        manifest_status = (getattr(art, "manifest_status", "") or "").strip().lower()
        if manifest_status == "invalid" or (
            require_artifact_manifest() and manifest_status != "valid"
        ):
            raise ValueError("制品 manifest 未通过校验，不能提交执行")
        wanted = [str(p).strip() for p in (body.entry_paths or []) if str(p).strip()]
        if wanted:
            from ....artifacts.users_artifacts import list_artifact_entries

            known = {str(item.get("path") or "") for item in list_artifact_entries(art)}
            if known:
                missing = [path for path in wanted if path not in known]
                if missing:
                    raise ValueError(
                        "制品中没有这些入口: " + ", ".join(missing[:5])
                    )

    if app_build_id:
        build = db_get(db, AppBuildRow, app_build_id)
        if build is None:
            raise LookupError(msg.APP_BUILD_NOT_FOUND_ID.format(app_build_id=app_build_id))
        if auth is not None:
            assert_can_access_resource(
                db,
                auth,
                resource_type="app_build",
                resource_id=str(build.id),
                project_id=str(build.project_id or ""),
                owner_username=str(build.uploaded_by or ""),
            )
        build_pid = str(build.project_id or "").strip()
        if project_id and build_pid and build_pid != project_id:
            raise PermissionError(f"安装包属于项目 {build_pid}，不能跨项目提交到项目 {project_id}")
        if not project_id and build.project_id:
            project_id = str(build.project_id)
        build_plat = (getattr(build, "platform", "") or "").strip().lower()
        if build_plat and plat in {"android", "ios"} and build_plat != plat:
            raise ValueError(f"安装包平台是 {build_plat}，任务平台是 {plat}")

    # 解析完制品/安装包归属后再校验写权限；空 project_id 一律拒绝（含平台管理员）
    if auth is not None:
        assert_can_write_project(db, auth, project_id)

    if created_by is not None:
        creator = (created_by or "").strip()
    elif auth is not None and getattr(auth, "kind", "") == "user":
        creator = auth.username or ""
    else:
        creator = ""

    depends_on = _normalize_depends_on(list(body.depends_on or []))
    for dep_id in depends_on:
        dep = db_get(db, JobRow, dep_id)
        if dep is None or not project_id or dep.project_id != project_id:
            # Hide jobs outside the project from the caller.
            raise LookupError(msg.JOB_DEPENDENCY_NOT_FOUND.format(job_id=dep_id))
        if auth is not None and not can_access_resource(
            db,
            auth,
            resource_type="job",
            resource_id=dep_id,
            project_id=project_id,
            owner_username=dep.created_by or "",
        ):
            raise LookupError(msg.JOB_DEPENDENCY_NOT_FOUND.format(job_id=dep_id))

    initial_status = JobStatus.PENDING.value
    initial_error: str | None = None
    if depends_on:
        dep_gate, dep_reason = _deps_claim_gate(db, depends_on, project_id)
        if dep_gate == "blocked":
            initial_status = JobStatus.FAILED.value
            initial_error = dep_reason or msg.JOB_DEPENDENCY_FAILED.format(
                job_id=depends_on[0], status=JobStatus.FAILED.value
            )

    # 纵深防御：即便绕过 JobCreate 校验，落库前再拦不安全 URL
    safe_webhook = validate_webhook_url((body.webhook_url or "").strip(), resolve=False)

    row = JobRow(
        id=new_id(),
        name=body.name or "Suite",
        status=initial_status,
        error=initial_error,
        project_dir=project_dir,
        artifact_id=artifact_id,
        app_build_id=app_build_id,
        project_id=project_id,
        platform=body.platform,
        parallel=bool(body.parallel),
        parallel_workers=int(body.parallel_workers or 0),
        backend_mode=body.backend_mode or "auto",
        web_engine=getattr(body, "web_engine", None) or "selenium",
        wda_bundle=body.wda_bundle or "",
        preferred_runner_id=body.preferred_runner_id,
        webhook_url=safe_webhook,
        created_by=creator,
    )
    if str(row.id) in depends_on:
        raise ValueError(msg.JOB_DEPENDENCY_SELF)
    row.device_udids = list(body.device_udids or [])
    row.entry_paths = list(body.entry_paths or [])
    row.design_case_revisions = design_case_revisions
    apply_deviceless_run_target(row)
    row.depends_on = depends_on
    db.add(row)
    if commit:
        db.commit()
    else:
        db.flush()
    db.refresh(row)
    out = job_to_out(row)
    if commit and initial_status == JobStatus.FAILED.value:
        _emit_job_failed_side_effects(out, row)
    warns = _job_create_warnings(db, row)
    if warns:
        try:
            return out.model_copy(update={"warnings": warns})
        except AttributeError:
            data = out.model_dump()
            data["warnings"] = warns
            return JobOut(**data)
    return out


def get_job(db: Session, job_id: str) -> JobOut | None:
    row = db_get(db, JobRow, job_id)
    return job_to_out(row) if row else None


def list_jobs(
    db: Session,
    *,
    page: int = 1,
    page_size: int = 50,
    project_id: str = "",
    q: str = "",
    status: str = "",
    auth=None,
) -> tuple[list[JobOut], int]:
    pid = (project_id or "").strip()
    term = (q or "").strip()
    st = (status or "").strip()
    stmt = select(JobRow).order_by(JobRow.created_at.desc())
    if auth and auth.org_id:
        stmt = stmt.where(JobRow.project_id.in_(select(ProjectRow.id).where(ProjectRow.org_id == auth.org_id)))
    if pid:
        if auth is not None:
            assert_can_access_project(db, auth, pid)
        stmt = stmt.where(JobRow.project_id == pid)
    if st:
        stmt = stmt.where(JobRow.status == st)
    if term:
        like = f"%{term}%"
        stmt = stmt.where(
            or_(
                JobRow.id.ilike(like),
                JobRow.name.ilike(like),
                JobRow.runner_id.ilike(like),
                JobRow.project_dir.ilike(like),
            )
        )
    size = max(1, min(200, int(page_size)))
    pg = max(1, int(page))
    if not pid and auth is not None:
        vis = resource_visibility_clause(
            db,
            auth,
            resource_type="job",
            id_col=JobRow.id,
            project_id_col=JobRow.project_id,
        )
        if vis is not None:
            stmt = stmt.where(vis)
    rows, total = paginate(db, stmt, page=pg, page_size=size)
    return [job_to_out(r) for r in rows], total


def _normalized_udids(raw: list[str] | None) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for x in raw or []:
        s = str(x or "").strip()
        if s and s not in seen:
            seen.add(s)
            out.append(s)
    return out


def _is_host_exclusive(job: JobRow) -> bool:
    """无 UDID 的 Job（web / 未指定设备）在同一 Runner 上互斥。"""
    return not _normalized_udids(list(job.device_udids or []))


def _runner_has_host_exclusive_job(db: Session, runner_id: str, now: datetime) -> bool:
    rows = db.scalars(
        select(JobRow).where(
            JobRow.runner_id == runner_id,
            or_(
                JobRow.status.in_(_CLAIM_ACTIVE),
                and_(
                    JobRow.status == JobStatus.CANCELLED.value,
                    JobRow.cancel_ack_at.is_(None),
                    JobRow.updated_at > cancellation_lease_cutoff(now),
                ),
            ),
        )
    )
    return any(_is_host_exclusive(row) for row in rows)


def _requested_udids_busy_on_runner(
    db: Session, runner_id: str, udids: list[str]
) -> bool:
    want = _normalized_udids(udids)
    if not want:
        return False
    rows = list(
        db.scalars(
            select(DeviceRow).where(
                DeviceRow.runner_id == runner_id,
                DeviceRow.udid.in_(want),
            )
        ).all()
    )
    return any(bool(str(getattr(d, "busy_job_id", None) or "").strip()) for d in rows)


def claim_job_wait(runner_id: str, *, wait_sec: int = 0) -> JobOut | None:
    """长轮询领取：短会话反复 ``claim_job``，避免长持请求 Session。

    ``wait_sec=0`` 时等价单次 claim。上限 30s，为心跳（90s）留余量。
    """
    sec = max(0, min(30, int(wait_sec or 0)))
    factory = session_factory()
    if factory is None:
        return None

    def _once() -> JobOut | None:
        db = factory()
        try:
            return claim_job(db, runner_id)
        finally:
            db.close()

    if sec <= 0:
        return _once()

    deadline = time.monotonic() + sec
    interval = 0.5
    while True:
        job = _once()
        if job is not None:
            return job
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None
        time.sleep(min(interval, remaining))
        interval = min(2.0, interval * 2.0)


def _claim_candidate_filters(runner: RunnerRow, runner_id: str) -> list:
    conds: list = [
        JobRow.status == JobStatus.PENDING.value,
        or_(
            JobRow.preferred_runner_id.is_(None),
            JobRow.preferred_runner_id == "",
            JobRow.preferred_runner_id == runner_id,
        ),
    ]
    scope_clause = runner_scope_project_clause(
        JobRow.project_id,
        org_id=(runner.org_id or "").strip(),
        project_ids=tuple(runner.project_ids or ()),
    )
    if scope_clause is not None:
        conds.append(scope_clause)
    return conds


def claim_job(db: Session, runner_id: str) -> JobOut | None:
    # Read-only fast-path: verify runner online and check for any eligible pending job
    # before acquiring a write lock on runners so idle runners generate zero DB write locks.
    pre_runner = db_get(db, RunnerRow, runner_id)
    if pre_runner is None or not is_online(pre_runner.last_heartbeat_at):
        raise PermissionError(msg.JOB_RUNNER_OFFLINE)
    has_pending = db.scalar(
        select(JobRow.id)
        .where(*_claim_candidate_filters(pre_runner, runner_id))
        .limit(1)
    )
    if has_pending is None:
        return None

    runner = lock_runner_for_execution(db, runner_id)
    if runner is None or not is_online(runner.last_heartbeat_at):
        raise PermissionError(msg.JOB_RUNNER_OFFLINE)

    scan_limit = claim_scan_limit()
    q = (
        select(JobRow)
        .where(*_claim_candidate_filters(runner, runner_id))
        .order_by(JobRow.created_at.asc(), JobRow.id.asc())
        .limit(scan_limit)
    )
    candidates = list(db.scalars(q).all())
    for job in candidates:
        if runner is None:
            # A previous candidate committed or rolled back the transaction.
            runner = lock_runner_for_execution(db, runner_id)
            if runner is None or not is_online(runner.last_heartbeat_at):
                raise PermissionError(msg.JOB_RUNNER_OFFLINE)
        now = utcnow()
        pref = (job.preferred_runner_id or "").strip()
        if pref and pref != runner_id:
            continue

        # Runner Token / 节点作用域：越权项目的任务直接跳过（不领取）
        if not runner_scope_allows_project(
            db,
            org_id=(runner.org_id or "").strip(),
            project_ids=tuple(runner.project_ids or ()),
            job_project_id=str(job.project_id or ""),
        ):
            continue

        job_plat = str(job.platform or "").strip().lower()
        runner_caps = {str(c).strip().lower() for c in (runner.capabilities or [])}
        udids = list(job.device_udids or [])
        if not runner_allowed_for_job(
            db,
            runner_id,
            str(job.project_id or ""),
            device_udids=udids,
            is_deviceless=is_deviceless_platform(job_plat),
            job_username=str(job.created_by or ""),
        ):
            continue

        if is_deviceless_platform(job_plat):
            # web / http：按 Runner 能力路由，不绑移动设备
            if job_plat not in runner_caps:
                continue
            if is_web_platform(job_plat):
                job_eng = str(getattr(job, "web_engine", None) or "selenium").strip().lower()
                if job_eng == "playwright" and "web-playwright" not in runner_caps:
                    continue
        else:
            # 移动：Runner 若声明了能力集，须包含该平台（堵纯 web Runner 误抢移动任务）
            if job_plat and runner_caps and job_plat not in runner_caps:
                continue
            # 有指定设备时：必须全在本 Runner、可调度且后端匹配（防止错节点领取）
            if udids:
                if not devices_ready_on_runner(
                    db,
                    runner_id,
                    udids,
                    platform=job_plat,
                    backend_mode=str(job.backend_mode or "auto"),
                    project_id=str(job.project_id or ""),
                    job_username=str(job.created_by or ""),
                ):
                    continue
            elif list(
                db.scalars(select(DeviceRow).where(DeviceRow.runner_id == runner_id)).all()
            ) and not runner_has_schedulable_device(
                db,
                runner_id,
                platform=job_plat,
                backend_mode=str(job.backend_mode or "auto"),
                project_id=str(job.project_id or ""),
                job_username=str(job.created_by or ""),
            ):
                # 无指定 UDID 但本机已上报设备：须至少一台匹配平台/后端的可调度设备
                continue

        # 任务池：本 Runner 已有 host-exclusive（web/无 UDID）占用时跳过，留 pending
        if _is_host_exclusive(job) and _runner_has_host_exclusive_job(db, runner_id, now):
            continue
        # 设备已占用：跳过本条试下一条，避免先 claim 再 rollback
        if udids and _requested_udids_busy_on_runner(db, runner_id, udids):
            continue

        # E2：depends_on 门禁（未就绪则跳过；前置失败则本任务失败）
        dep_ids = list(getattr(job, "depends_on", None) or [])
        if dep_ids:
            gate, reason = _deps_claim_gate(db, dep_ids, job.project_id)
            if gate == "waiting":
                continue
            if gate == "blocked":
                blocked = db_get(db, JobRow, job.id)
                if blocked is not None and blocked.status == JobStatus.PENDING.value:
                    blocked.status = JobStatus.FAILED.value
                    blocked.error = reason or msg.JOB_DEPENDENCY_FAILED.format(
                        job_id=dep_ids[0], status=JobStatus.FAILED.value
                    )
                    blocked.updated_at = now
                    cascaded_failed = _fail_pending_dependents(db, blocked.id)
                    db.commit()
                    db.refresh(blocked)
                    _emit_job_failed_side_effects(job_to_out(blocked), blocked)
                    _emit_cascaded_failed_side_effects(cascaded_failed)
                    runner = None
                continue

        # 条件更新：仅当仍为 pending 时抢占，避免 TOCTOU 双 claim
        result = db.execute(
            update(JobRow)
            .where(
                JobRow.id == job.id,
                JobRow.status == JobStatus.PENDING.value,
            )
            .values(
                status=JobStatus.CLAIMED.value,
                runner_id=runner_id,
                claimed_at=now,
                updated_at=now,
            )
        )
        if int(getattr(result, "rowcount", 0) or 0) != 1:
            continue
        # 重新加载并占用设备（仍在同一事务意图下；失败则回退 pending）
        chosen = db_get(db, JobRow, job.id)
        if chosen is None or chosen.status != JobStatus.CLAIMED.value:
            db.rollback()
            runner = None
            continue
        try:
            occupy_devices(
                db,
                runner_id,
                list(chosen.device_udids or []),
                chosen.id,
                project_id=str(chosen.project_id or ""),
                job_username=str(chosen.created_by or ""),
            )
            db.commit()
        except _CLAIM_ROLLBACK_ERRS:
            db.rollback()
            runner = None
            continue
        db.refresh(chosen)
        return job_to_out(chosen)
    return None


def _lock_current_runner_job(
    db: Session, job_id: str, runner_id: str, claimed_at: datetime | None,
    *, allow_expired_terminal: bool = False,
) -> JobRow:
    row = db_get(db, JobRow, job_id)
    if row is None:
        raise LookupError(msg.JOB_NOT_FOUND)
    if row.runner_id != runner_id:
        raise PermissionError(msg.JOB_NOT_CLAIMED_BY_RUNNER)
    if (allow_expired_terminal and claimed_at is None and row.status == JobStatus.FAILED.value
            and row.claimed_at is None):
        return row
    generation = require_job_claim_generation(db, row, runner_id, claimed_at)
    lock_job_upload_claim(db, job_id, runner_id, generation)
    db.refresh(row)
    return row


def mark_job_running(
    db: Session, job_id: str, runner_id: str, *, claimed_at: datetime | None = None
) -> JobOut:
    row = _lock_current_runner_job(db, job_id, runner_id, claimed_at)
    if row.status == JobStatus.CANCELLED.value:
        raise ValueError(msg.JOB_CANCELLED)
    if row.status not in (JobStatus.CLAIMED.value, JobStatus.RUNNING.value):
        raise ValueError(msg.JOB_INVALID_STATUS_TRANSITION.format(status=row.status))
    row.status = JobStatus.RUNNING.value
    row.updated_at = utcnow()
    db.commit()
    db.refresh(row)
    return job_to_out(row)


def nack_job(
    db: Session, job_id: str, runner_id: str, *,
    reason: str = "", claimed_at: datetime | None = None,
) -> JobOut:
    """槽位冲突或 Runner 优雅停机：CLAIMED / RUNNING → pending，清设备占用。不是业务失败。"""
    row = _lock_current_runner_job(db, job_id, runner_id, claimed_at)
    if row.status == JobStatus.CANCELLED.value:
        now = utcnow()
        clear_device_busy(db, job_id)
        if row.cancel_ack_at is None:
            row.cancel_ack_at = now
        row.updated_at = now
        db.commit()
        db.refresh(row)
        return job_to_out(row)
    if row.status not in (JobStatus.CLAIMED.value, JobStatus.RUNNING.value):
        raise ValueError(msg.JOB_INVALID_STATUS_TRANSITION.format(status=row.status))
    row.status = JobStatus.PENDING.value
    row.runner_id = None
    row.claimed_at = None
    invalidate_requeued_report(row)
    row.updated_at = utcnow()
    clear_device_busy(db, job_id)
    db.commit()
    db.refresh(row)
    note = (reason or "").strip()
    if note:
        try:
            from .logs import append_job_log as _append_job_log_mirrored

            _append_job_log_mirrored(job_id, f"[runner] nack: {note}\n")
        except _BEST_EFFORT_ERRS:
            pass
    return job_to_out(row)


def complete_job(
    db: Session, job_id: str, runner_id: str, body: JobResultIn, *,
    claimed_at: datetime | None = None,
) -> JobOut:
    row = _lock_current_runner_job(db, job_id, runner_id, claimed_at, allow_expired_terminal=True)
    if row.status == JobStatus.CANCELLED.value:
        if row.cancel_ack_at is None:
            # 已取消：Runner 确认已停止后，释放本任务仍持有的设备占用。
            clear_device_busy(db, job_id)
            row.cancel_ack_at = row.updated_at = utcnow()
            note = f"; runner: {body.error}" if body.error else ""
            if note and not (row.error or "").endswith(note):
                row.error = (row.error or "") + note
        db.commit()
        db.refresh(row)
        if (body.log or "").strip():
            try:
                from .logs import append_job_log as _append_job_log_mirrored

                _append_job_log_mirrored(job_id, body.log or "", replace=True)
            except _BEST_EFFORT_ERRS:
                pass
        return job_to_out(row)
    # reclaim / 其它终态：不再被 late complete 覆盖为 succeeded
    if row.status not in (JobStatus.CLAIMED.value, JobStatus.RUNNING.value):
        return job_to_out(row)
    if body.status not in (JobStatus.SUCCEEDED, JobStatus.FAILED):
        raise ValueError(msg.JOB_INVALID_RESULT_STATUS)

    if (body.error or "").startswith("device_offline:"):
        row.status = JobStatus.PENDING.value
        row.runner_id = None
        row.claimed_at = None
        invalidate_requeued_report(row)
        row.error = body.error or "device_offline: 设备掉线，任务退回等待"
        row.updated_at = utcnow()
        clear_device_busy(db, job_id)
        db.commit()
        db.refresh(row)
        return job_to_out(row)

    status_val = str(body.status.value)
    row.status = status_val
    row.error = body.error or ""
    row.updated_at = utcnow()
    clear_device_busy(db, job_id)

    report_payload = None
    if body.report is not None:
        rep = row.report
        if rep is None:
            rep = ReportRow(id=new_id(), job_id=row.id)
            db.add(rep)
            row.report = rep
        rep.report_path = body.report.report_path or ""
        rep.passed = int(body.report.passed or 0)
        rep.failed = int(body.report.failed or 0)
        rep.total = int(body.report.total or 0)
        rep.duration_ms = int(body.report.duration_ms or 0)
        rep.summary = body.report.summary or ""
        apply_version_snapshot(db, rep, row)
        report_payload = body.report.model_dump()

    cascaded_failed: list[tuple[JobOut, str]] = []
    if body.status == JobStatus.FAILED:
        cascaded_failed = _fail_pending_dependents(db, row.id)
    finalize_report_result(db, row)
    from ..schedules.callbacks import on_job_finished

    on_job_finished(db, row.id, passed=(body.status == JobStatus.SUCCEEDED), commit=False)
    db.commit()
    db.refresh(row)
    if (body.log or "").strip():
        try:
            from .logs import append_job_log as _append_job_log_mirrored

            _append_job_log_mirrored(job_id, body.log or "", replace=True)
        except _BEST_EFFORT_ERRS:
            pass
    out = job_to_out(row)
    event = "job.succeeded" if body.status == JobStatus.SUCCEEDED else "job.failed"
    try:
        _fire_job_webhook(event, out, row, report=report_payload)
    except (*_BEST_EFFORT_ERRS, SQLAlchemyError):
        pass
    try:
        note_job_terminal(status_val)
    except _BEST_EFFORT_ERRS:
        pass
    if body.status == JobStatus.FAILED:
        try:
            # 延迟：可选告警通道（SMTP/webhook），失败任务才触发
            from ....ops.notify import notify_alert

            if alert_on_failed():
                notify_alert(
                    "job.failed",
                    summary=f"任务失败: {out.name or out.id}",
                    detail={"job": out.model_dump(mode="json"), "report": report_payload},
                )
        except (*_BEST_EFFORT_ERRS, SQLAlchemyError):
            pass
    _emit_cascaded_failed_side_effects(cascaded_failed)
    return out


def cancel_job(
    db: Session, job_id: str, *, reason: str = "cancelled by user", allow_terminal: bool = False
) -> JobOut:
    row = db_get(db, JobRow, job_id)
    if row is None:
        raise LookupError(msg.JOB_NOT_FOUND)
    db.execute(
        update(JobRow).where(JobRow.id == job_id)
        .values(status=JobRow.status)
        .execution_options(synchronize_session=False)
    )
    db.refresh(row)
    if row.status in (
        JobStatus.SUCCEEDED.value,
        JobStatus.FAILED.value,
        JobStatus.CANCELLED.value,
    ):
        if allow_terminal:
            return job_to_out(row)
        raise ValueError(msg.JOB_CANNOT_CANCEL_STATUS.format(status=row.status))
    row.status = JobStatus.CANCELLED.value
    row.error = (row.error or "") or reason
    row.updated_at = utcnow()
    # claimed/running 的设备占用保留到 Runner complete ACK，避免旧进程尚未退出时
    # 同一物理设备被新任务并发领取。pending 任务本身没有设备占用。
    cascaded_failed = _fail_pending_dependents(db, row.id)
    from ..schedules.callbacks import on_job_finished

    on_job_finished(db, row.id, passed=False, commit=False)
    db.commit()
    db.refresh(row)
    out = job_to_out(row)
    try:
        _fire_job_webhook("job.cancelled", out, row)
    except (*_BEST_EFFORT_ERRS, SQLAlchemyError):
        pass
    try:
        note_job_terminal(JobStatus.CANCELLED.value)
    except _BEST_EFFORT_ERRS:
        pass
    _emit_cascaded_failed_side_effects(cascaded_failed)
    return out


def retry_job(db: Session, job_id: str, auth=None) -> JobOut:
    """从终态任务克隆新 pending 任务（同制品/设备等）。"""
    row = db_get(db, JobRow, job_id)
    if row is None:
        raise LookupError(msg.JOB_NOT_FOUND)
    if row.status not in (
        JobStatus.SUCCEEDED.value,
        JobStatus.FAILED.value,
        JobStatus.CANCELLED.value,
    ):
        raise ValueError(msg.JOB_CANNOT_RETRY_STATUS.format(status=row.status))
    if auth is not None:
        assert_can_access_resource(
            db,
            auth,
            resource_type="job",
            resource_id=row.id,
            project_id=row.project_id or "",
            owner_username=row.created_by or "",
            need_write=True,
        )
    remapped_deps: list[str] = []
    for dep_id in list(getattr(row, "depends_on", None) or []):
        dep_row = db_get(db, JobRow, dep_id)
        if dep_row is not None and str(dep_row.status or "") in _DEP_BAD:
            descendants = _retry_descendants(
                db, dep_id, project_id=str(row.project_id or "")
            )
            if descendants:
                remapped_deps.append(str(descendants[-1].id))
                continue
        remapped_deps.append(dep_id)

    body = JobCreate(
        name=row.name or "Suite",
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
        depends_on=remapped_deps,
    )
    # 单事务原子创建子任务并绑定 parent_job_id，提交后再发 webhook
    out = create_job(
        db,
        body,
        auth=auth,
        design_case_revisions=row.design_case_revisions,
        commit=False,
    )
    child = db_get(db, JobRow, out.id)
    if child is not None:
        child.parent_job_id = row.id
        db.commit()
        db.refresh(child)
        final_out = job_to_out(child)
        if out.warnings:
            try:
                final_out = final_out.model_copy(update={"warnings": out.warnings})
            except AttributeError:
                data = final_out.model_dump()
                data["warnings"] = out.warnings
                final_out = JobOut(**data)
        if child.status == JobStatus.FAILED.value:
            _emit_job_failed_side_effects(final_out, child)
        return final_out
    db.commit()
    return out


def _fire_job_webhook_url(
    event: str,
    out: JobOut,
    *,
    webhook_url: str = "",
    report: dict | None = None,
) -> None:
    # 延迟：可选通知通道，避免生命周期模块急切拉 SMTP/webhook
    from ....ops.notify import notify_job_event

    notify_job_event(
        event,
        out.model_dump(mode="json"),
        report=report,
        override_url=webhook_url or "",
    )


def _fire_job_webhook(
    event: str,
    out: JobOut,
    row: JobRow,
    *,
    report: dict | None = None,
) -> None:
    _fire_job_webhook_url(
        event,
        out,
        webhook_url=row.webhook_url or "",
        report=report,
    )


def job_log_exists(job_id: str) -> bool:
    try:
        return job_log_path(job_id).is_file()
    except ValueError:
        return False


_TERMINAL_JOB_STATUSES = frozenset(
    {
        JobStatus.SUCCEEDED.value,
        JobStatus.FAILED.value,
        JobStatus.CANCELLED.value,
    }
)


_PURGED_LOG_LOCK = threading.Lock()
_PURGED_LOG_JOB_IDS: OrderedDict[str, None] = OrderedDict()
_PURGED_LOG_CACHE_MAX = 10_000
_PURGED_LOG_EVICT_BATCH = 1_000


def purge_job_logs(
    db: Session,
    *,
    older_than_days: int | None = None,
) -> tuple[int, int]:
    """删除早于 N 天的终态 Job 日志文件；不删 JobRow。返回 (deleted, days_used)。"""
    days = (
        job_log_retention_days()
        if older_than_days is None
        else max(0, int(older_than_days))
    )
    if days <= 0:
        return 0, days
    cutoff = utcnow() - timedelta(days=days)
    rows = list(
        db.scalars(
            select(JobRow)
            .where(
                JobRow.status.in_(tuple(_TERMINAL_JOB_STATUSES)),
                JobRow.updated_at < cutoff,
            )
            .order_by(JobRow.updated_at.desc())
            .limit(500)
        ).all()
    )
    from .logs import delete_job_log, job_log_path

    deleted = 0
    for row in rows:
        try:
            # 已确认清理过的终态历史任务，只要本地没有新日志，直接跳过，避免 S3 周期重复 head_object
            with _PURGED_LOG_LOCK:
                already_purged = row.id in _PURGED_LOG_JOB_IDS
                if already_purged:
                    _PURGED_LOG_JOB_IDS.move_to_end(row.id)
            if already_purged and not job_log_path(row.id).exists():
                continue
            if delete_job_log(row.id, raise_on_s3_error=True):
                deleted += 1
            with _PURGED_LOG_LOCK:
                if len(_PURGED_LOG_JOB_IDS) >= _PURGED_LOG_CACHE_MAX:
                    for _ in range(_PURGED_LOG_EVICT_BATCH):
                        if not _PURGED_LOG_JOB_IDS:
                            break
                        _PURGED_LOG_JOB_IDS.popitem(last=False)
                _PURGED_LOG_JOB_IDS[row.id] = None
        except Exception:  # noqa: BLE001
            # 含 ValueError 及 S3 删除失败：不记入已清理缓存，下个调度周期自动重试
            continue
    return deleted, days


def job_is_terminal(job_id: str) -> bool:
    """短生命周期会话查询任务是否已终态（供 SSE 轮询，避免长持请求 Session）。"""
    factory = session_factory()
    if factory is None:
        return False
    db = factory()
    try:
        row = db_get(db, JobRow, job_id)
        if row is None:
            return True
        return (row.status or "") in _TERMINAL_JOB_STATUSES
    finally:
        db.close()


_RECLAIM_REQUEUE_TAG_RE = _re.compile(r"\[requeue\s+(\d+)/\d+\]")


def _parse_reclaim_requeue_count(error: str | None) -> int:
    m = _RECLAIM_REQUEUE_TAG_RE.search(error or "")
    if not m:
        return 0
    try:
        return max(0, int(m.group(1)))
    except ValueError:
        return 0


def _format_reclaim_requeue_error(base_error: str, count: int, cap: int) -> str:
    cleaned = _RECLAIM_REQUEUE_TAG_RE.sub("", base_error or "").strip()
    tag = f"[requeue {count}/{cap}]"
    return f"{cleaned} {tag}".strip()


def _job_lost_device(db: Session, row: JobRow) -> bool:
    """目标手机已从该 Runner 消失或被标为 offline 时，僵死任务才退回等待。"""
    udids = [str(u).strip() for u in (row.device_udids or []) if str(u).strip()]
    if not udids:
        return False
    rid = (row.runner_id or "").strip()
    found = list(
        db.scalars(
            select(DeviceRow).where(
                DeviceRow.udid.in_(udids),
                DeviceRow.runner_id == rid,
            )
        ).all()
    )
    if len(found) < len(set(udids)):
        return True
    return any((d.state or "").strip().lower() == "offline" for d in found)


def reclaim_stale_jobs(db: Session, *, older_than_sec: int | None = None) -> list[str]:
    """Runner 已离线且超时的 claimed/running：手机已掉线则退回 pending，否则标失败。

    支持任务心跳的节点以任务更新时间为准。旧节点继续使用节点在线状态。
    条件 UPDATE 领取，避免多实例重复回收与重复告警。
    """
    sec = job_stale_sec() if older_than_sec is None else max(0, int(older_than_sec))
    if sec <= 0:
        return []
    cutoff = utcnow() - timedelta(seconds=sec)
    rows = list(
        db.scalars(
            select(JobRow).where(
                JobRow.status.in_([JobStatus.CLAIMED.value, JobStatus.RUNNING.value]),
                JobRow.updated_at < cutoff,
            ).order_by(JobRow.id)
        ).all()
    )
    ids: list[str] = []
    failed_jobs: list[tuple[JobOut, JobRow]] = []
    cascaded_failed: list[tuple[JobOut, str]] = []
    from ..schedules.callbacks import on_job_finished

    touched = False
    now = utcnow()
    for row in rows:
        current_claim = (
            update(JobRow)
            .where(
                JobRow.id == row.id,
                JobRow.status == row.status,
                JobRow.runner_id == row.runner_id,
                JobRow.claimed_at == row.claimed_at,
                JobRow.updated_at == row.updated_at,
            )
            .execution_options(synchronize_session=False)
        )
        rid = (row.runner_id or "").strip()
        if rid:
            runner = db_get(db, RunnerRow, rid)
            if (runner is not None and JOB_LEASE_HEARTBEAT_CAPABILITY not in runner.capabilities
                    and is_online(runner.last_heartbeat_at)):
                renewed = db.execute(current_claim.values(updated_at=now))
                touched |= getattr(renewed, "rowcount", 0) == 1
                continue
        err = (row.error or "") or f"reclaimed: stale >{sec}s"
        requeue = _job_lost_device(db, row)
        if requeue:
            max_requeues = job_max_reclaim_retries()
            prior_requeues = _parse_reclaim_requeue_count(row.error)
            if prior_requeues >= max_requeues:
                requeue = False
                err = (
                    f"reclaimed: exceeded max requeue retries ({max_requeues}); "
                    "device offline or disappeared"
                )
            else:
                err = _format_reclaim_requeue_error(err, prior_requeues + 1, max_requeues)
        values: dict = {"error": err, "updated_at": now, "claimed_at": None}
        if requeue:
            values.update(
                status=JobStatus.PENDING.value,
                runner_id=None,
            )
        else:
            values["status"] = JobStatus.FAILED.value
        result = db.execute(current_claim.values(**values))
        if int(getattr(result, "rowcount", 0) or 0) != 1:
            continue
        clear_device_busy(db, row.id)
        db.refresh(row)
        if requeue:
            invalidate_requeued_report(row)
        else:
            cascaded_failed.extend(_fail_pending_dependents(db, row.id))
            on_job_finished(db, row.id, passed=False, commit=False)
            failed_jobs.append((job_to_out(row), row))
        ids.append(row.id)
    if ids or touched:
        db.commit()
    for out, row in failed_jobs:
        try:
            _fire_job_webhook("job.failed", out, row)
        except (*_BEST_EFFORT_ERRS, SQLAlchemyError):
            pass
        try:
            note_job_terminal(JobStatus.FAILED.value)
        except _BEST_EFFORT_ERRS:
            pass
    _emit_cascaded_failed_side_effects(cascaded_failed)
    if ids:
        try:
            note_stale_reclaimed(len(ids))
        except _BEST_EFFORT_ERRS:
            pass
        try:
            # 延迟：可选告警通道（SMTP/webhook），过期回收才触发
            from ....ops.notify import notify_alert

            if alert_on_stale():
                notify_alert(
                    "jobs.stale_reclaimed",
                    summary=f"回收僵死任务 {len(ids)} 个",
                    detail={"job_ids": ids, "older_than_sec": sec},
                )
        except _BEST_EFFORT_ERRS:
            pass
    # 顺带回收终态/缺失 Job 留下的孤儿占用（与心跳保 busy 正交）
    try:
        reconcile_orphan_device_busy(db)
    except _BEST_EFFORT_ERRS:
        pass
    return ids
