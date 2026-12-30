"""报告列表、对比与存储。"""

from __future__ import annotations

import io
import json
import logging
import os
import shutil
import tempfile
import zipfile
from datetime import datetime, timedelta
from pathlib import Path

from ...core import api_messages as msg

from sqlalchemy import delete, func, or_, select, update
from sqlalchemy.orm import Session

from .compare import compare_case_lists, refine_verdict
from autopilot_platform.core.schemas import ReportIndex

from autopilot_platform.core.constants import JobStatus
from ...core.models import ArtifactRow, AppBuildRow, JobRow, ProjectRow, ReportRow, db_get, new_id, utcnow
from ...core.settings import job_report_retention_days, reports_root
from ..execution.job_claims import lock_job_upload_claim, require_job_upload_claim
from ..shared.pagination import paginate

log = logging.getLogger(__name__)

_EVIDENCE_POINTER = ".evidence-current"
_EVIDENCE_VERSION_PREFIX = ".evidence-version-"
_REPORT_TERMINAL_STATES = (JobStatus.SUCCEEDED.value, JobStatus.FAILED.value, JobStatus.CANCELLED.value)


class ReportStorageError(OSError):
    """A report file could not be stored."""


def _legacy_evidence_root(job_dir: Path) -> Path:
    try:
        name = (job_dir / _EVIDENCE_POINTER).read_text(encoding="ascii").strip()
    except FileNotFoundError:
        return job_dir / "evidence"
    if not name.startswith(_EVIDENCE_VERSION_PREFIX) or Path(name).name != name:
        raise ValueError("无效的证据存储索引")
    return job_dir / name


def _stage_evidence(job_dir: Path, archive) -> Path:
    stage = Path(tempfile.mkdtemp(prefix=_EVIDENCE_VERSION_PREFIX, dir=job_dir))
    try:
        _extract_evidence(stage, archive)
    except BaseException:
        shutil.rmtree(stage, ignore_errors=True)
        raise
    return stage


def _extract_evidence(root: Path, archive) -> None:
    max_entries = 2000
    max_total_bytes = 512 * 1024 * 1024
    total_bytes = 0
    resolved_root = root.resolve()
    try:
        with zipfile.ZipFile(io.BytesIO(archive) if isinstance(archive, bytes) else archive) as zf:
            infos = zf.infolist()
            if len(infos) > max_entries:
                raise ValueError(f"证据压缩包条目过多（>{max_entries}）")
            if sum(info.file_size for info in infos) > max_total_bytes:
                raise ValueError("证据压缩包解压总大小超出限制")
            for info in infos:
                if info.is_dir():
                    continue
                rel = info.filename.replace("\\", "/").lstrip("/")
                if ".." in rel.split("/"):
                    continue
                for prefix in ("reports/evidence/", "evidence/"):
                    if rel.startswith(prefix):
                        rel = rel[len(prefix):]
                        break
                target = (root / rel).resolve()
                if not target.is_relative_to(resolved_root):
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                with zf.open(info) as incoming, target.open("wb") as output:
                    while chunk := incoming.read(1024 * 1024):
                        total_bytes += len(chunk)
                        if total_bytes > max_total_bytes:
                            raise ValueError("证据压缩包解压总大小超出限制")
                        output.write(chunk)
    except zipfile.BadZipFile as exc:
        raise ValueError(f"无效的证据压缩包：{exc}") from exc


def _read_result_json(data: bytes) -> dict:
    def reject_constant(value: str):
        raise ValueError(f"result.json 中的数值无效：{value}")

    try:
        payload = json.loads(data, parse_constant=reject_constant)
    except (UnicodeDecodeError, RecursionError, ValueError) as exc:
        raise ValueError("无效的 result.json 文件。") from exc
    if not isinstance(payload, dict):
        raise ValueError("result.json 的顶层必须是对象。")
    suite = payload.get("suite", {})
    if not isinstance(suite, dict):
        raise ValueError("result.json 的 suite 必须是对象。")
    for key in ("passed", "failed", "total", "duration_ms"):
        value = suite.get(key, 0)
        if type(value) is not int or not 0 <= value <= 2_147_483_647:
            raise ValueError(f"result.json 的 suite.{key} 必须是非负整数。")
    if not isinstance(suite.get("summary", ""), str) or not isinstance(payload.get("cases", []), list):
        raise ValueError("result.json 的摘要或用例列表格式无效。")
    return payload


def _write_report_file(
    job_dir: Path, suffix: str, source: Path | None, data: bytes | None
) -> Path:
    # The DB pointer changes only after the new immutable file is complete.
    with tempfile.NamedTemporaryFile(dir=job_dir, suffix=suffix, prefix=".report-", delete=False) as output:
        path = Path(output.name)
        try:
            if source is None:
                output.write(data or b"")
            else:
                with source.open("rb") as incoming:
                    shutil.copyfileobj(incoming, output)
            output.flush()
            os.fsync(output.fileno())
        except BaseException:
            output.close()
            path.unlink(missing_ok=True)
            raise
    return path


def _job_evidence_root(job: JobRow) -> Path | None:
    job_dir = (reports_root() / job.id).resolve()
    report = job.report
    if report is not None and report.pending_delete_at is not None:
        return None
    if report is None or report.evidence_path is None:
        return _legacy_evidence_root(job_dir).resolve()
    if not report.evidence_path:
        return None
    path = Path(report.evidence_path).resolve()
    return path if path.is_relative_to(job_dir) else None


def _sync_result_cases(db: Session, job: JobRow, payload: dict) -> None:
    from ..design.automation_sync import apply_result_json_to_logical_cases
    from .case_trends import sync_case_runs

    apply_result_json_to_logical_cases(db, payload, project_id=str(job.project_id or ""),
                                       pinned_revisions=job.design_case_revisions)
    sync_case_runs(db, job, payload)


def finalize_report_result(db: Session, job: JobRow) -> None:
    """Apply current-run results only once the job reaches its terminal disposition."""
    report = job.report
    if report is None or not report.result_json_path:
        return
    try:
        path = resolve_job_result_json_path(db, job.id)
        payload = _read_result_json(path.read_bytes())
    except (OSError, ValueError):
        log.warning("could not read structured result for job %s", job.id)
        return
    _sync_result_cases(db, job, payload)


def invalidate_requeued_report(job: JobRow) -> None:
    """Retain the row for retention, but detach every output from the abandoned claim."""
    report = job.report
    if report is None:
        return
    report.evidence_path = ""
    report.result_json_path = ""
    report.stored_path = ""
    report.report_path = ""
    report.passed = 0
    report.failed = 0
    report.total = 0
    report.duration_ms = 0
    report.summary = ""
    report.created_at = utcnow()


def _version_fields_from_job(db: Session, job: JobRow) -> dict:
    """从 Job 解析制品/应用资源快照（结档时写入 reports）。"""
    artifact_id = (getattr(job, "artifact_id", None) or "").strip() or None
    app_build_id = (getattr(job, "app_build_id", None) or "").strip() or None
    artifact_name = ""
    app_build_name = ""
    app_version_name = ""
    app_platform = ""
    if artifact_id:
        art = db_get(db, ArtifactRow, artifact_id)
        if art is not None:
            artifact_name = str(art.name or art.filename or "")
    if app_build_id:
        build = db_get(db, AppBuildRow, app_build_id)
        if build is not None:
            app_build_name = str(build.name or build.filename or "")
            app_version_name = str(build.version_name or "")
            app_platform = str(build.platform or "")
    if not app_platform:
        app_platform = str(job.platform or "")
    return {
        "artifact_id": artifact_id,
        "artifact_name": artifact_name,
        "app_build_id": app_build_id,
        "app_build_name": app_build_name,
        "app_version_name": app_version_name,
        "app_platform": app_platform,
    }


def apply_version_snapshot(db: Session, rep: ReportRow, job: JobRow) -> None:
    """把任务关联的制品/应用版本冻结到报告行。"""
    meta = _version_fields_from_job(db, job)
    rep.artifact_id = meta["artifact_id"]
    rep.artifact_name = meta["artifact_name"]
    rep.app_build_id = meta["app_build_id"]
    rep.app_build_name = meta["app_build_name"]
    rep.app_version_name = meta["app_version_name"]
    rep.app_platform = meta["app_platform"]


def report_to_index(db: Session, r: ReportRow, job: JobRow | None = None) -> ReportIndex:
    if job is None:
        job = db_get(db, JobRow, r.job_id)
    # 旧报告无冻结字段时，实时回退 Job（尽力而为）
    artifact_id = getattr(r, "artifact_id", None) or (job.artifact_id if job else None)
    app_build_id = getattr(r, "app_build_id", None) or (
        getattr(job, "app_build_id", None) if job else None
    )
    artifact_name = getattr(r, "artifact_name", "") or ""
    app_build_name = getattr(r, "app_build_name", "") or ""
    app_version_name = getattr(r, "app_version_name", "") or ""
    app_platform = getattr(r, "app_platform", "") or ""
    if job is not None and (not artifact_name or not app_build_name) and (
        artifact_id or app_build_id
    ):
        live = _version_fields_from_job(db, job)
        if not artifact_name:
            artifact_name = live["artifact_name"]
        if not app_build_name:
            app_build_name = live["app_build_name"]
        if not app_version_name:
            app_version_name = live["app_version_name"]
        if not app_platform:
            app_platform = live["app_platform"]
    return ReportIndex(
        job_id=r.job_id,
        report_path=r.report_path or "",
        passed=r.passed,
        failed=r.failed,
        total=r.total,
        duration_ms=r.duration_ms,
        summary=r.summary or "",
        stored=bool((r.stored_path or "").strip()),
        artifact_id=artifact_id,
        artifact_name=artifact_name,
        app_build_id=app_build_id,
        app_build_name=app_build_name,
        app_version_name=app_version_name,
        app_platform=app_platform or (job.platform if job else "") or "",
        job_name=(job.name if job else "") or "",
        project_id=(job.project_id if job else "") or "",
        platform=(job.platform if job else "") or "",
    )


def list_reports(
    db: Session,
    *,
    page: int = 1,
    page_size: int = 50,
    project_id: str = "",
    artifact_id: str = "",
    app_build_id: str = "",
    platform: str = "",
    auth=None,
) -> tuple[list[ReportIndex], int]:
    from ...authz.acl import resource_visibility_clause

    q = (
        select(ReportRow)
        .where(ReportRow.pending_delete_at.is_(None))
        .order_by(ReportRow.created_at.desc())
    )
    pid = (project_id or "").strip()
    aid = (artifact_id or "").strip()
    bid = (app_build_id or "").strip()
    plat = (platform or "").strip().lower()
    if pid and auth is not None:
        from ...tenancy.projects import assert_can_access_project

        assert_can_access_project(db, auth, pid)
    org_id = (auth.org_id or "") if auth else ""
    need_auth_filter = auth is not None and not pid
    need_job_join = bool(pid or plat or org_id or aid or bid)
    if need_auth_filter:
        q = q.join(JobRow, ReportRow.job_id == JobRow.id)
    elif need_job_join:
        q = q.outerjoin(JobRow, ReportRow.job_id == JobRow.id)
    if org_id:
        q = q.where(JobRow.project_id.in_(select(ProjectRow.id).where(ProjectRow.org_id == org_id)))
    if pid:
        q = q.where(JobRow.project_id == pid)
    if plat:
        q = q.where(JobRow.platform == plat)
    if aid:
        q = q.where(
            (ReportRow.artifact_id == aid)
            | ((ReportRow.artifact_id.is_(None)) & (JobRow.artifact_id == aid))
        )
    if bid:
        q = q.where(
            (ReportRow.app_build_id == bid)
            | ((ReportRow.app_build_id.is_(None)) & (JobRow.app_build_id == bid))
        )
    if need_auth_filter and auth is not None:
        vis = resource_visibility_clause(
            db,
            auth,
            resource_type="job",
            id_col=JobRow.id,
            project_id_col=JobRow.project_id,
        )
        if vis is not None:
            q = q.where(vis)
    size = max(1, min(200, int(page_size)))
    pg = max(1, int(page))
    rows, total = paginate(db, q, page=pg, page_size=size)
    job_ids = list({r.job_id for r in rows if r.job_id})
    jobs_by_id = (
        {
            j.id: j
            for j in db.scalars(select(JobRow).where(JobRow.id.in_(job_ids))).all()
        }
        if job_ids
        else {}
    )
    return [report_to_index(db, r, jobs_by_id.get(r.job_id)) for r in rows], total


def _report_snapshot(db: Session, job_id: str, auth=None) -> dict:
    from ...authz.acl import assert_can_access_resource

    jid = (job_id or "").strip()
    if not jid:
        raise ValueError(msg.REPORT_JOB_ID_REQUIRED)
    job = db_get(db, JobRow, jid)
    if job is None:
        raise LookupError(msg.JOB_NOT_FOUND)
    if auth is not None:
        assert_can_access_resource(
            db,
            auth,
            resource_type="job",
            resource_id=job.id,
            project_id=job.project_id or "",
            owner_username=job.created_by or "",
        )
    rep = job.report
    if rep is None or rep.pending_delete_at is not None:
        raise LookupError(msg.REPORT_NOT_FOUND_JOB.format(job_id=jid))
    idx = report_to_index(db, rep, job)
    return {
        "job_id": job.id,
        "job_name": job.name or "",
        "job_status": job.status or "",
        "parent_job_id": job.parent_job_id or "",
        "platform": job.platform or "",
        "passed": int(rep.passed or 0),
        "failed": int(rep.failed or 0),
        "total": int(rep.total or 0),
        "duration_ms": int(rep.duration_ms or 0),
        "summary": rep.summary or "",
        "stored": bool((rep.stored_path or "").strip()),
        "created_at": job.created_at.isoformat() if job.created_at else "",
        "artifact_id": idx.artifact_id or "",
        "artifact_name": idx.artifact_name or "",
        "app_build_id": idx.app_build_id or "",
        "app_build_name": idx.app_build_name or "",
        "app_version_name": idx.app_version_name or "",
        "app_platform": idx.app_platform or "",
    }


def _load_result_cases(db: Session, job_id: str) -> list | None:
    """读取已上传 result.json 的 cases[]；缺失则 None（对比仍可用汇总数字）。"""
    try:
        path = resolve_job_result_json_path(db, job_id)
    except (LookupError, FileNotFoundError, OSError):
        return None
    try:
        payload = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError, TypeError, ValueError):
        return None
    if not isinstance(payload, dict):
        return None
    cases = payload.get("cases")
    return cases if isinstance(cases, list) else None


def compare_reports(db: Session, left_job_id: str, right_job_id: str, auth=None) -> dict:
    """对比两个任务的报告指标（right - left 为 delta），并附用例级 diff。"""
    left_id = (left_job_id or "").strip()
    right_id = (right_job_id or "").strip()
    if not left_id or not right_id:
        raise ValueError(msg.REPORT_COMPARE_IDS_REQUIRED)
    if left_id == right_id:
        raise ValueError(msg.REPORT_COMPARE_SAME)
    left = _report_snapshot(db, left_id, auth=auth)
    right = _report_snapshot(db, right_id, auth=auth)
    keys = ("passed", "failed", "total", "duration_ms")
    delta: dict[str, int | float | None] = {k: int(right[k]) - int(left[k]) for k in keys}

    def pass_rate(snapshot: dict) -> float | None:
        if not snapshot["total"]:
            return None
        return float(snapshot["passed"]) / float(snapshot["total"])

    lp, rp = pass_rate(left), pass_rate(right)
    delta["pass_rate"] = None if lp is None or rp is None else round(rp - lp, 4)
    verdict = "same"
    failed_d = int(delta["failed"] or 0)
    passed_d = int(delta["passed"] or 0)
    duration_d = int(delta["duration_ms"] or 0)
    if failed_d < 0 <= passed_d:
        verdict = "improved"
    elif failed_d > 0 or (passed_d < 0 <= failed_d):
        verdict = "regressed"
    elif duration_d != 0 and failed_d == 0 and passed_d == 0:
        verdict = "timing_only"
    same_app = (left.get("app_build_id") or "") == (right.get("app_build_id") or "")
    same_art = (left.get("artifact_id") or "") == (right.get("artifact_id") or "")
    left_cases = _load_result_cases(db, left_id)
    right_cases = _load_result_cases(db, right_id)
    available = left_cases is not None and right_cases is not None
    case_diff = compare_case_lists(left_cases or [], right_cases or [])
    if available:
        verdict = refine_verdict(verdict, case_diff)
    return {
        "left": left,
        "right": right,
        "delta": delta,
        "verdict": verdict,
        "same_app_build": same_app,
        "same_artifact": same_art,
        "cases": {
            "available": available,
            **case_diff,
        },
    }


def _cleanup_superseded_report_files(
    dest_dir: Path,
    *,
    keep_paths: set[str],
    old_paths: list[str],
) -> None:
    """After DB commit, remove superseded versioned report files/evidence dirs inside ``dest_dir``."""
    try:
        resolved_dest = dest_dir.resolve()
    except OSError:
        return
    if not resolved_dest.is_dir():
        return

    keep_resolved: set[Path] = set()
    for raw in keep_paths:
        text = (raw or "").strip()
        if not text:
            continue
        try:
            keep_resolved.add(Path(text).resolve())
        except OSError:
            continue

    candidates: set[Path] = set()
    for raw in old_paths:
        text = (raw or "").strip()
        if not text:
            continue
        try:
            candidates.add(Path(text).resolve())
        except OSError:
            continue

    try:
        for entry in resolved_dest.iterdir():
            name = entry.name
            if name.startswith(_EVIDENCE_VERSION_PREFIX) or name.startswith(".report-"):
                try:
                    candidates.add(entry.resolve())
                except OSError:
                    continue
    except OSError as exc:
        log.warning("failed to scan superseded report files in %s: %s", resolved_dest, exc)

    for candidate in candidates:
        if candidate in keep_resolved or candidate == resolved_dest:
            continue
        try:
            candidate.relative_to(resolved_dest)
        except ValueError:
            continue
        name = candidate.name
        if not (name.startswith(_EVIDENCE_VERSION_PREFIX) or name.startswith(".report-")):
            continue
        try:
            if candidate.is_dir():
                shutil.rmtree(candidate)
            elif candidate.exists():
                candidate.unlink(missing_ok=True)
        except OSError as exc:
            log.warning("failed to clean up superseded report path %s: %s", candidate, exc)


def store_job_report(
    db: Session,
    job_id: str,
    *,
    data: bytes | None = None,
    source_path=None,
    filename: str = "report.html",
    runner_id: str,
    claimed_at: datetime | None,
) -> ReportIndex:
    """Store a report or its evidence for the current Runner claim.

    Heavy disk/ZIP/fsync work is staged into a temporary directory BEFORE
    acquiring the DB write lock via ``lock_job_upload_claim`` so the lock is
    held only for an atomic rename and metadata commit.
    """
    source = Path(source_path) if source_path else None
    size_bytes = source.stat().st_size if source is not None and source.is_file() else len(data or b"")
    if size_bytes <= 0:
        raise ValueError(msg.REPORT_EMPTY)

    # Lightweight read-only preflight before staging to avoid disk work for unauthorized callers.
    pre_row = db_get(db, JobRow, job_id)
    if pre_row is None:
        raise LookupError(msg.JOB_NOT_FOUND)
    require_job_upload_claim(db, pre_row, runner_id, claimed_at)
    if pre_row.report is not None and pre_row.report.pending_delete_at is not None:
        raise ReportStorageError("报告正在清理，请稍后重试。")

    name = (filename or "").strip().lower()
    root = reports_root()
    dest_dir = root / job_id
    stage_root: Path | None = None
    staged_evidence_dir: Path | None = None
    staged_file: Path | None = None
    json_payload: dict | None = None
    moved_target: Path | None = None

    try:
        try:
            root.mkdir(parents=True, exist_ok=True)
            stage_root = Path(tempfile.mkdtemp(prefix=".report-stage-", dir=root))
            if name.endswith(".zip"):
                staged_evidence_dir = _stage_evidence(stage_root, source or (data or b""))
            elif name.endswith(".json"):
                content = source.read_bytes() if source is not None else (data or b"")
                json_payload = _read_result_json(content)
                staged_file = _write_report_file(stage_root, ".json", None, content)
            else:
                staged_file = _write_report_file(stage_root, ".html", source, data)
        except OSError as exc:
            log.warning("report storage staging failed for job %s: %s", job_id, exc)
            raise ReportStorageError("报告文件暂时无法保存，请重试。") from exc

        # Acquire short DB write lock only after staging/extraction/fsync is complete.
        lock_job_upload_claim(db, job_id, runner_id, claimed_at)
        row = db_get(db, JobRow, job_id)
        if row is None:
            raise LookupError(msg.JOB_NOT_FOUND)
        db.refresh(row)
        rep = row.report
        if rep is not None and rep.pending_delete_at is not None:
            raise ReportStorageError("报告正在清理，请稍后重试。")
        if rep is None:
            rep = ReportRow(id=new_id(), job_id=row.id)
            db.add(rep)
            row.report = rep

        prev_paths = [
            str(rep.evidence_path or ""),
            str(rep.result_json_path or ""),
            str(rep.stored_path or ""),
        ]

        try:
            dest_dir.mkdir(parents=True, exist_ok=True)
            if staged_evidence_dir is not None:
                if rep.evidence_path is None and not rep.result_json_path:
                    legacy_result = dest_dir / "result.json"
                    if legacy_result.is_file():
                        rep.result_json_path = str(legacy_result.resolve())
                final_dir = dest_dir / staged_evidence_dir.name
                os.replace(staged_evidence_dir, final_dir)
                moved_target = final_dir
                rep.evidence_path = str(final_dir.resolve())
            elif json_payload is not None and staged_file is not None:
                suite = json_payload.get("suite") or {}
                if not rep.total:
                    rep.passed = suite.get("passed", 0)
                    rep.failed = suite.get("failed", 0)
                    rep.total = suite.get("total", 0)
                    rep.duration_ms = suite.get("duration_ms", 0)
                    rep.summary = suite.get("summary") or rep.summary or ""
                final_file = dest_dir / staged_file.name
                os.replace(staged_file, final_file)
                moved_target = final_file
                rep.result_json_path = str(final_file.resolve())
                if row.status in (JobStatus.SUCCEEDED.value, JobStatus.FAILED.value):
                    _sync_result_cases(db, row, json_payload)
            elif staged_file is not None:
                final_file = dest_dir / staged_file.name
                os.replace(staged_file, final_file)
                moved_target = final_file
                rep.stored_path = str(final_file.resolve())
                if not rep.report_path:
                    rep.report_path = filename or "report.html"
        except OSError as exc:
            log.warning("report storage commit move failed for job %s: %s", job_id, exc)
            raise ReportStorageError("报告文件暂时无法保存，请重试。") from exc

        apply_version_snapshot(db, rep, row)
        db.commit()
        moved_target = None
        db.refresh(rep)
        _cleanup_superseded_report_files(
            dest_dir,
            keep_paths={
                str(rep.evidence_path or ""),
                str(rep.result_json_path or ""),
                str(rep.stored_path or ""),
            },
            old_paths=prev_paths,
        )
        return report_to_index(db, rep, row)
    except BaseException:
        if moved_target is not None:
            if moved_target.is_dir():
                shutil.rmtree(moved_target, ignore_errors=True)
            else:
                moved_target.unlink(missing_ok=True)
        raise
    finally:
        if stage_root is not None:
            shutil.rmtree(stage_root, ignore_errors=True)


def resolve_job_result_json_path(db: Session, job_id: str):
    row = db_get(db, JobRow, job_id)
    if row is None or row.report is None or row.report.pending_delete_at is not None:
        raise LookupError(msg.REPORT_NOT_FOUND)
    stored = (getattr(row.report, "result_json_path", None) or "").strip()
    if not stored:
        # 兼容：同目录约定文件名
        candidate = reports_root() / job_id / "result.json"
        if row.report.evidence_path is None and candidate.is_file():
            return candidate.resolve()
        raise FileNotFoundError("result.json 尚未上传")
    root = reports_root().resolve()
    p = Path(stored).resolve()
    try:
        p.relative_to(root)
    except ValueError as exc:
        raise FileNotFoundError(msg.REPORT_PATH_INVALID) from exc
    if not p.is_file():
        raise FileNotFoundError(stored)
    return p


def resolve_job_report_path(db: Session, job_id: str):
    row = db_get(db, JobRow, job_id)
    if row is None or row.report is None or row.report.pending_delete_at is not None:
        raise LookupError(msg.REPORT_NOT_FOUND)
    stored = (row.report.stored_path or "").strip()
    if not stored:
        raise FileNotFoundError(msg.REPORT_FILE_MISSING)
    root = reports_root().resolve()
    p = Path(stored).resolve()
    try:
        p.relative_to(root)
    except ValueError as exc:
        raise FileNotFoundError(msg.REPORT_PATH_INVALID) from exc
    if not p.is_file():
        raise FileNotFoundError(stored)
    return p


def resolve_job_evidence_file(db: Session, job_id: str, rel_path: str):
    """解析 reports_root/{job_id}/evidence 下的安全相对路径。"""
    row = db_get(db, JobRow, job_id)
    if row is None:
        raise LookupError(msg.JOB_NOT_FOUND)
    raw = (rel_path or "").replace("\\", "/").lstrip("/")
    if not raw or ".." in raw.split("/"):
        raise FileNotFoundError(msg.REPORT_PATH_INVALID)
    # 兼容 result.json 中的 reports/evidence/... 前缀
    for prefix in ("reports/evidence/", "evidence/"):
        if raw.startswith(prefix):
            raw = raw[len(prefix) :]
            break
    if not raw or ".." in raw.split("/"):
        raise FileNotFoundError(msg.REPORT_PATH_INVALID)
    root = _job_evidence_root(row)
    if root is None or not root.is_dir():
        raise FileNotFoundError("evidence 尚未上传")
    target = (root / raw).resolve()
    try:
        target.relative_to(root)
    except ValueError as exc:
        raise FileNotFoundError(msg.REPORT_PATH_INVALID) from exc
    if not target.is_file():
        raise FileNotFoundError(raw)
    return target


def list_job_evidence_files(db: Session, job_id: str, *, limit: int = 200) -> list[dict[str, str]]:
    """列举已解压的 evidence 文件（相对 evidence/ 根）。无目录时返回空列表。"""
    row = db_get(db, JobRow, job_id)
    if row is None:
        raise LookupError(msg.JOB_NOT_FOUND)
    root = _job_evidence_root(row)
    if root is None or not root.is_dir():
        return []
    cap = max(1, min(int(limit or 200), 500))
    out: list[dict[str, str]] = []
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        try:
            rel = path.relative_to(root).as_posix()
        except ValueError:
            continue
        if ".." in rel.split("/"):
            continue
        low = rel.lower()
        if low.endswith(".mp4"):
            kind = "video"
        elif low.endswith((".png", ".jpg", ".jpeg", ".gif", ".webp")):
            kind = "image"
        else:
            kind = "file"
        out.append({"path": rel, "kind": kind})
        if len(out) >= cap:
            break
    return out


def _lock_report_job_for_retention(db: Session, job_id: str) -> bool:
    # The upload path also takes the job lock before reading or writing the report.
    locked = db.execute(
        update(JobRow)
        .where(JobRow.id == job_id, JobRow.status.in_(_REPORT_TERMINAL_STATES))
        .values(claimed_at=JobRow.claimed_at)
        .execution_options(synchronize_session=False)
    )
    return getattr(locked, "rowcount", 0) == 1 or db_get(db, JobRow, job_id) is None


def purge_job_reports(
    db: Session,
    *,
    older_than_days: int | None = None,
) -> tuple[int, int]:
    """重试既有清理并处理过期终态报告，返回 (deleted, days_used)。"""
    days = (
        job_report_retention_days()
        if older_than_days is None
        else max(0, int(older_than_days))
    )
    if days <= 0:
        return 0, days
    now = utcnow()
    cutoff = now - timedelta(days=days)
    eligible = or_(ReportRow.pending_delete_at.is_not(None), ReportRow.created_at < cutoff)
    candidates = db.execute(
        select(ReportRow.id, ReportRow.job_id)
        .where(eligible)
        .order_by(ReportRow.job_id)
    ).all()
    pending = []
    for report_id, job_id in candidates:
        if not _lock_report_job_for_retention(db, job_id):
            continue
        marked = db.execute(
            update(ReportRow)
            .where(ReportRow.id == report_id, eligible)
            .values(pending_delete_at=func.coalesce(ReportRow.pending_delete_at, now))
            .execution_options(synchronize_session=False)
        )
        if getattr(marked, "rowcount", 0) == 1:
            pending.append((report_id, job_id))
    # Once committed, all report readers hide these rows even after partial file removal.
    db.commit()

    root = reports_root()
    deleted = 0
    for report_id, job_id in pending:
        if not _lock_report_job_for_retention(db, job_id):
            db.rollback()
            continue
        tombstone = (ReportRow.id == report_id, ReportRow.pending_delete_at.is_not(None))
        locked = db.execute(
            update(ReportRow)
            .where(*tombstone)
            .values(pending_delete_at=ReportRow.pending_delete_at)
            .execution_options(synchronize_session=False)
        )
        if getattr(locked, "rowcount", 0) != 1:
            db.rollback()
            continue
        try:
            dest = root / job_id
            if dest.is_dir():
                shutil.rmtree(dest)
        except OSError as exc:
            log.warning("report retention deferred for job %s: %s", job_id, exc)
            db.rollback()
            continue
        db.execute(delete(ReportRow).where(*tombstone))
        db.commit()
        deleted += 1
    return deleted, days
