"""平台计划后台扫描线程（AUD-2026-13：无独立 MQ，见 ADR_scheduler_no_mq）。"""

from __future__ import annotations

import logging
import threading
from typing import Optional

from ..core.settings import database_url, schedule_loop_enabled, schedule_tick_sec

logger = logging.getLogger(__name__)

_stop = threading.Event()
_thread: Optional[threading.Thread] = None


def purge_expired_tokens_and_orphan_acls(db) -> tuple[int, int]:
    """清理已过期/已吊销的 RefreshTokenRow 与悬空 ResourceAclRow。"""
    from sqlalchemy import delete, or_, select

    from ..core.models import (
        AppBuildRow,
        ArtifactRow,
        JobRow,
        RefreshTokenRow,
        ResourceAclRow,
        ScheduleRow,
        utcnow,
    )

    now = utcnow()
    tok_res = db.execute(
        delete(RefreshTokenRow).where(
            or_(
                RefreshTokenRow.expires_at < now,
                RefreshTokenRow.revoked.is_(True),
            )
        )
    )
    tokens_deleted = int(getattr(tok_res, "rowcount", 0) or 0)

    acls_deleted = 0
    type_models = (
        ("artifact", ArtifactRow),
        ("job", JobRow),
        ("schedule", ScheduleRow),
        ("app_build", AppBuildRow),
    )
    known_types = tuple(t for t, _ in type_models)
    unknown_res = db.execute(
        delete(ResourceAclRow).where(~ResourceAclRow.resource_type.in_(known_types))
    )
    acls_deleted += int(getattr(unknown_res, "rowcount", 0) or 0)
    for rtype, model in type_models:
        res = db.execute(
            delete(ResourceAclRow).where(
                ResourceAclRow.resource_type == rtype,
                ~ResourceAclRow.resource_id.in_(select(model.id)),
            )
        )
        acls_deleted += int(getattr(res, "rowcount", 0) or 0)

    if tokens_deleted or acls_deleted:
        db.commit()
    return tokens_deleted, acls_deleted


def _safe_rollback(db) -> None:
    try:
        db.rollback()
    except Exception:  # noqa: BLE001
        pass


def _run_tick(db) -> None:
    from sqlalchemy.exc import SQLAlchemyError

    from ..artifacts.app_builds import purge_app_builds
    from ..artifacts.cleanup import retry_storage_deletions
    from ..artifacts.users_artifacts import purge_artifacts
    from ..core.settings import app_build_retention_days, artifact_retention_days
    from ..services.shared.errors import BEST_EFFORT_ERRS
    from ..services.execution.schedules import tick as sched_svc
    from ..services.execution.jobs.recovery import reclaim_stale_jobs
    from ..services.execution.jobs.lifecycle import purge_job_logs
    from ..services.reports.storage import purge_job_reports
    from .scheduler_lock import try_acquire_scheduler_lease
    from . import audit as audit_svc
    from ..services.observability.fleet_alerts import tick_fleet_alerts

    # 单次 tick 失败不拖垮守护线程；PostgreSQL 报错后必须 rollback 避免 InFailedSqlTransaction
    _tick_errs = (*BEST_EFFORT_ERRS, SQLAlchemyError)

    def _renew_lease(phase: str) -> bool:
        if not try_acquire_scheduler_lease(db):
            logger.warning("scheduler leader lease lost before %s; aborting tick", phase)
            return False
        return True

    try:
        if not try_acquire_scheduler_lease(db):
            logger.debug("schedule tick skipped (not DB leader)")
            return
        ids = sched_svc.tick_due_schedules(db)
        retry_storage_deletions(db)
        if ids:
            logger.info("schedule tick created jobs: %s", ids)
        try:
            from ..services.remote.reservations import expire_reservations
            from ..services.remote.sessions import expire_remote_sessions

            expire_reservations(db)
            expire_remote_sessions(db)
        except _tick_errs as remote_exc:
            _safe_rollback(db)
            logger.warning("remote expire tick failed: %s", remote_exc)
        if not _renew_lease("reclaim_stale_jobs"):
            return
        stale = reclaim_stale_jobs(db)
        if stale:
            logger.info("reclaimed stale jobs: %s", stale)
            try:
                audit_svc.write_audit(
                    db,
                    action="job.reclaim",
                    actor="scheduler",
                    actor_kind="system",
                    resource_type="job",
                    detail=(
                        f"count={len(stale)};"
                        f"job_ids={','.join(stale[:20])}"
                    ),
                )
            except _tick_errs as audit_exc:
                _safe_rollback(db)
                logger.warning("reclaim audit failed: %s", audit_exc)
        if not _renew_lease("retention_purges"):
            return
        try:
            deleted, days = purge_job_reports(db)
            if deleted:
                logger.info(
                    "purged %s job reports older than %s days", deleted, days
                )
                audit_svc.write_audit(
                    db,
                    action="report.purge",
                    actor="scheduler",
                    actor_kind="system",
                    resource_type="report",
                    detail=f"deleted={deleted} days={days}",
                )
        except _tick_errs as purge_exc:
            _safe_rollback(db)
            logger.warning("report purge failed: %s", purge_exc)
        try:
            deleted, days = purge_job_logs(db)
            if deleted:
                logger.info(
                    "purged %s job log file(s) older than %s days", deleted, days
                )
                audit_svc.write_audit(
                    db,
                    action="job_log.purge",
                    actor="scheduler",
                    actor_kind="system",
                    resource_type="job_log",
                    detail=f"deleted={deleted} days={days}",
                )
        except _tick_errs as jl_exc:
            _safe_rollback(db)
            logger.warning("job log purge failed: %s", jl_exc)
        try:
            if artifact_retention_days() > 0:
                deleted, days = purge_artifacts(db)
                if deleted:
                    logger.info(
                        "purged %s artifact(s) older than %s days", deleted, days
                    )
                    audit_svc.write_audit(
                        db,
                        action="artifact.purge",
                        actor="scheduler",
                        actor_kind="system",
                        resource_type="artifact",
                        detail=f"deleted={deleted} days={days}",
                    )
        except _tick_errs as art_exc:
            _safe_rollback(db)
            logger.warning("artifact purge failed: %s", art_exc)
        try:
            if app_build_retention_days() > 0:
                deleted, days = purge_app_builds(db)
                if deleted:
                    logger.info(
                        "purged %s app build(s) older than %s days", deleted, days
                    )
                    audit_svc.write_audit(
                        db,
                        action="app_build.purge",
                        actor="scheduler",
                        actor_kind="system",
                        resource_type="app_build",
                        detail=f"deleted={deleted} days={days}",
                    )
        except _tick_errs as ab_exc:
            _safe_rollback(db)
            logger.warning("app build purge failed: %s", ab_exc)
        try:
            deleted, days = audit_svc.purge_audit_logs(db)
            if deleted:
                logger.info(
                    "purged %s audit log row(s) older than %s days", deleted, days
                )
        except _tick_errs as al_exc:
            _safe_rollback(db)
            logger.warning("audit log purge failed: %s", al_exc)
        try:
            tok_del, acl_del = purge_expired_tokens_and_orphan_acls(db)
            if tok_del or acl_del:
                logger.info(
                    "purged %s refresh token(s) and %s orphan resource ACL(s)",
                    tok_del,
                    acl_del,
                )
        except _tick_errs as tok_exc:
            _safe_rollback(db)
            logger.warning("token/acl purge failed: %s", tok_exc)
        if not _renew_lease("alerts_and_webhooks"):
            return
        try:
            fleet = tick_fleet_alerts(db)
            if fleet.get("runner_offline"):
                logger.info("runner offline alerts: %s", fleet["runner_offline"])
            if fleet.get("device_pool_empty"):
                logger.info("device pool empty alert fired")
        except _tick_errs as fleet_exc:
            _safe_rollback(db)
            logger.warning("fleet alert tick failed: %s", fleet_exc)
        try:
            from .webhook_outbox import process_pending_webhooks

            wh_stats = process_pending_webhooks(db)
            if wh_stats.get("processed"):
                logger.info("webhook outbox tick: %s", wh_stats)
        except _tick_errs as wh_exc:
            _safe_rollback(db)
            logger.warning("webhook outbox tick failed: %s", wh_exc)
    except _tick_errs as exc:
        _safe_rollback(db)
        logger.warning("schedule tick failed: %s", exc)


def _loop() -> None:
    # 延迟到调度线程启动后再加载 jobs/reports，避免 import 本模块时拉起重栈
    from ..core.db import session_factory

    while not _stop.wait(schedule_tick_sec()):
        factory = session_factory()
        if factory is None:
            continue
        db = factory()
        try:
            _run_tick(db)
        finally:
            db.close()


def start_schedule_loop() -> None:
    global _thread
    if not schedule_loop_enabled():
        logger.info("schedule loop disabled (MC_SCHEDULE_ENABLED)")
        return
    if _thread is not None and _thread.is_alive():
        return
    db_url = database_url()
    logger.warning(
        "Schedule loop enabled (tick=%ss): one DB leader via ops_locks. "
        "Deploy as single active scheduler per database "
        "(or MC_SCHEDULE_ENABLED=0 on followers). "
        "SQLite is single-writer — prefer PostgreSQL for multi-instance HA. db=%s",
        schedule_tick_sec(),
        "sqlite" if db_url.startswith("sqlite") else "non-sqlite",
    )
    _stop.clear()
    _thread = threading.Thread(target=_loop, name="mc-schedule-tick", daemon=True)
    _thread.start()
    logger.info("schedule loop started (tick=%ss)", schedule_tick_sec())


def stop_schedule_loop() -> None:
    global _thread
    _stop.set()
    t = _thread
    _thread = None
    if t is not None:
        t.join(timeout=2.0)
