"""细粒度资源 ACL：同一组织内跨项目分享执行资源；无 project_id 不是可见通道。"""

from __future__ import annotations

from ..core import api_messages as msg

from sqlalchemy import ColumnElement, and_, false, or_, select
from sqlalchemy.orm import Session

from autopilot_platform.core.schemas import AclGrantIn, AclGrantOut

from ..auth import AuthContext, pat_scope_allows_target
from ..core.list_page import slice_page
from ..core.models import OrganizationMemberRow, ProjectRow, ResourceAclRow, UserRow, db_get, new_id
from ..tenancy.projects import is_platform_admin, visible_project_filter


RESOURCE_TYPES = frozenset({"artifact", "job", "schedule", "app_build"})


def has_acl(
    db: Session,
    user_id: str,
    resource_type: str,
    resource_id: str,
    *,
    need_write: bool = False,
) -> bool:
    rows = list(
        db.scalars(
            select(ResourceAclRow).where(
                ResourceAclRow.resource_type == resource_type,
                ResourceAclRow.resource_id == resource_id,
                ResourceAclRow.user_id == user_id,
            )
        ).all()
    )
    if not rows:
        return False
    if not need_write:
        return True
    return any((r.permission or "read") == "write" for r in rows)


def can_access_resource(
    db: Session,
    auth: AuthContext,
    *,
    resource_type: str,
    resource_id: str,
    project_id: str = "",
    owner_username: str = "",
    need_write: bool = False,
) -> bool:
    """执行资源访问：委托 rbac.can（含项目角色 / ACL / Runner / PAT 作用域）。"""
    rtype = (resource_type or "").strip().lower()
    if rtype not in RESOURCE_TYPES:
        return False
    if not pat_scope_allows_target(db, auth, project_id=project_id):
        return False
    from .rbac import ACTION_READ, ACTION_WRITE, can

    return can(
        db,
        auth,
        rtype,
        ACTION_WRITE if need_write else ACTION_READ,
        project_id=project_id,
        resource_id=resource_id,
        owner_username=owner_username,
        allow_resource_acl=True,
    )


def runner_can_access_assigned_resource(
    db: Session,
    auth: AuthContext,
    *,
    resource_type: str,
    resource_id: str,
    need_write: bool = False,
) -> bool:
    """Runner Token：仅可访问已分配任务及其制品/应用。

    - 独立 Token：仅本 runner_id 的任务
    - 全局执行 Token（无 runner_id、非 admin）：任意 runner 的 claimed/running 任务相关资源
    """
    from autopilot_platform.core.constants import JobStatus

    from ..auth import runner_scope_allows_project
    from ..core.models import JobRow

    target_id = (resource_id or "").strip()
    if not target_id:
        return False
    rid = (auth.runner_id or "").strip()
    write_ok = frozenset({JobStatus.CLAIMED.value, JobStatus.RUNNING.value})
    q = select(JobRow)
    if resource_type == "job":
        q = q.where(JobRow.id == target_id)
    elif resource_type == "artifact":
        q = q.where(JobRow.artifact_id == target_id)
    elif resource_type == "app_build":
        q = q.where(JobRow.app_build_id == target_id)
    else:
        return False
    if rid:
        q = q.where(JobRow.runner_id == rid)
    if need_write or not rid:
        # 全局执行通道：不得枚举历史任务资源，仅进行中；写操作同样仅限进行中任务
        q = q.where(JobRow.status.in_(list(write_ok)))
    for job in db.scalars(q).all():
        if rid and not runner_scope_allows_project(
            db,
            org_id=auth.org_id,
            project_ids=auth.project_ids,
            job_project_id=str(job.project_id or ""),
        ):
            continue
        return True
    return False


def assert_can_access_resource(
    db: Session,
    auth: AuthContext,
    *,
    resource_type: str,
    resource_id: str,
    project_id: str = "",
    owner_username: str = "",
    need_write: bool = False,
) -> None:
    if not can_access_resource(
        db,
        auth,
        resource_type=resource_type,
        resource_id=resource_id,
        project_id=project_id,
        owner_username=owner_username,
        need_write=need_write,
    ):
        raise PermissionError(msg.ACL_NO_ACCESS)


def assert_can_manage_acl(
    db: Session,
    auth: AuthContext,
    *,
    resource_type: str,
    resource_id: str,
    project_id: str = "",
    owner_username: str = "",
) -> None:
    """仅项目成员(写) / 平台 admin 可分享。无 project_id 的脏行不能再经 ACL 打开通道。"""
    pid = (project_id or "").strip()
    if not pid:
        raise PermissionError(msg.PROJECT_ID_REQUIRED)
    if not pat_scope_allows_target(db, auth, project_id=pid):
        raise PermissionError(msg.ACL_NO_ACCESS)
    if is_platform_admin(auth):
        return
    assert_can_access_resource(
        db,
        auth,
        resource_type=resource_type,
        resource_id=resource_id,
        project_id=pid,
        owner_username=owner_username,
        need_write=True,
    )


def _resolve_resource_meta(db: Session, resource_type: str, resource_id: str) -> tuple[str, str]:
    """返回 (project_id, owner_username)。"""
    if resource_type == "artifact":
        from ..core.models import ArtifactRow

        row = db_get(db, ArtifactRow, resource_id)
        if row is None:
            raise LookupError(msg.ARTIFACT_NOT_FOUND)
        return row.project_id or "", row.uploaded_by or ""
    if resource_type == "job":
        from ..core.models import JobRow

        row = db_get(db, JobRow, resource_id)
        if row is None:
            raise LookupError(msg.JOB_NOT_FOUND)
        return row.project_id or "", row.created_by or ""
    if resource_type == "schedule":
        from ..core.models import ScheduleRow

        row = db_get(db, ScheduleRow, resource_id)
        if row is None:
            raise LookupError(msg.SCHEDULE_NOT_FOUND)
        return row.project_id or "", row.created_by or ""
    if resource_type == "app_build":
        from ..core.models import AppBuildRow

        row = db_get(db, AppBuildRow, resource_id)
        if row is None:
            raise LookupError(msg.APP_BUILD_NOT_FOUND)
        return row.project_id or "", row.uploaded_by or ""
    raise ValueError(f"unsupported resource_type: {resource_type}")


def grant_acl(db: Session, body: AclGrantIn, auth: AuthContext) -> AclGrantOut:
    rtype = (body.resource_type or "").strip().lower()
    rid = (body.resource_id or "").strip()
    if rtype not in RESOURCE_TYPES:
        raise ValueError(msg.ACL_RESOURCE_TYPE)
    if not rid:
        raise ValueError(msg.ACL_RESOURCE_ID_REQUIRED)
    perm = (body.permission or "read").strip() or "read"
    if perm not in ("read", "write"):
        raise ValueError(msg.ACL_PERMISSION)
    project_id, owner = _resolve_resource_meta(db, rtype, rid)
    assert_can_manage_acl(
        db,
        auth,
        resource_type=rtype,
        resource_id=rid,
        project_id=project_id,
        owner_username=owner,
    )
    user = db.scalars(select(UserRow).where(UserRow.username == body.username.strip())).first()
    if user is None:
        raise LookupError(msg.AUTH_USER_NOT_FOUND)
    if project_id:
        from .rbac import user_in_project_org

        if not user_in_project_org(db, user.id, project_id):
            raise PermissionError(msg.PROJECT_MEMBER_MUST_BE_ORG_MEMBER)
    existing = db.scalars(
        select(ResourceAclRow).where(
            ResourceAclRow.resource_type == rtype,
            ResourceAclRow.resource_id == rid,
            ResourceAclRow.user_id == user.id,
        )
    ).first()
    if existing:
        existing.permission = perm
        db.commit()
        db.refresh(existing)
        return _acl_out(existing, user.username)
    row = ResourceAclRow(
        id=new_id(),
        resource_type=rtype,
        resource_id=rid,
        user_id=user.id,
        permission=perm,
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    return _acl_out(row, user.username)


def list_acl(
    db: Session,
    auth: AuthContext,
    *,
    resource_type: str,
    resource_id: str,
    page: int = 1,
    page_size: int = 50,
) -> tuple[list[AclGrantOut], int]:
    rtype = (resource_type or "").strip().lower()
    rid = (resource_id or "").strip()
    project_id, owner = _resolve_resource_meta(db, rtype, rid)
    assert_can_access_resource(
        db,
        auth,
        resource_type=rtype,
        resource_id=rid,
        project_id=project_id,
        owner_username=owner,
    )
    rows = list(
        db.scalars(
            select(ResourceAclRow).where(
                ResourceAclRow.resource_type == rtype,
                ResourceAclRow.resource_id == rid,
            )
        ).all()
    )
    size = max(1, min(200, int(page_size)))
    pg = max(1, int(page))
    page_rows, total = slice_page(rows, page=pg, page_size=size)
    out: list[AclGrantOut] = []
    for r in page_rows:
        u = db_get(db, UserRow, r.user_id)
        out.append(_acl_out(r, u.username if u else ""))
    return out, total


def revoke_acl(db: Session, acl_id: str, auth: AuthContext) -> AclGrantOut:
    """撤销 ACL；返回撤销前快照供审计。"""
    row = db_get(db, ResourceAclRow, acl_id)
    if row is None:
        raise LookupError(msg.ACL_NOT_FOUND)
    project_id, owner = _resolve_resource_meta(
        db, str(row.resource_type), str(row.resource_id)
    )
    assert_can_manage_acl(
        db,
        auth,
        resource_type=str(row.resource_type),
        resource_id=str(row.resource_id),
        project_id=project_id,
        owner_username=owner,
    )
    u = db_get(db, UserRow, row.user_id)
    snap = _acl_out(row, u.username if u else "")
    db.delete(row)
    db.commit()
    return snap


def _acl_out(row: ResourceAclRow, username: str) -> AclGrantOut:
    return AclGrantOut(
        id=row.id,
        resource_type=row.resource_type,
        resource_id=row.resource_id,
        user_id=row.user_id,
        username=username,
        permission=row.permission or "read",
        created_at=row.created_at,
    )


def filter_resources_by_acl(
    db: Session,
    auth: AuthContext,
    rows: list,
    *,
    resource_type: str,
    project_attr: str = "project_id",
    owner_attr: str = "uploaded_by",
    id_attr: str = "id",
) -> list:
    """按可见项目 + 同组织 ACL 过滤；无 project_id 行不可见。

    ``owner_attr`` 仅保留调用方兼容；创建者通道已取消，过滤不再使用。
    """
    _ = owner_attr  # API 兼容形参
    has_pat_scope = bool(
        (getattr(auth, "token_id", "") or "").strip()
        and (
            (getattr(auth, "token_project_id", "") or "").strip()
            or (getattr(auth, "token_org_id", "") or "").strip()
        )
    )
    if is_platform_admin(auth):
        if not has_pat_scope:
            return rows
        return [
            r
            for r in rows
            if pat_scope_allows_target(
                db, auth, project_id=(getattr(r, project_attr, None) or "").strip()
            )
        ]
    if auth.kind != "user":
        return rows
    allowed_projects = visible_project_filter(db, auth) or set()
    shared_ids = set(
        db.scalars(
            select(ResourceAclRow.resource_id).where(
                ResourceAclRow.resource_type == resource_type,
                ResourceAclRow.user_id == auth.user_id,
            )
        ).all()
    )
    from .rbac import user_in_project_org

    out = []
    for r in rows:
        pid = (getattr(r, project_attr, None) or "").strip()
        rid = getattr(r, id_attr, "")
        if pid:
            if has_pat_scope and not pat_scope_allows_target(db, auth, project_id=pid):
                continue
            if pid in allowed_projects:
                out.append(r)
                continue
            # 同组织 ACL 才有效；跨组织残留分享丢弃
            if rid in shared_ids and user_in_project_org(db, auth.user_id, pid):
                out.append(r)
            continue
        continue
    return out


def acl_overfetch_limit(limit: int, offset: int) -> int:
    """ACL 过滤前多取一些行，降低跳页空洞。"""
    base = max(int(limit) + int(offset), int(limit), 1)
    return max(base * 3, int(limit) or 1)


def window_after_acl(rows: list, *, allow, limit: int, offset: int) -> list:
    """对已排序的候选行做 ACL 过滤，再按 offset/limit 取窗口（对齐 list_reports）。"""
    out: list = []
    skipped = 0
    for r in rows:
        if not allow(r):
            continue
        if skipped < offset:
            skipped += 1
            continue
        out.append(r)
        if len(out) >= limit:
            break
    return out


def in_clause_chunked(
    col,
    values: set[str] | list[str] | tuple[str, ...],
    *,
    chunk_size: int = 500,
) -> ColumnElement[bool]:
    """Build a bounded-parameter ``IN`` predicate (chunked to stay below DB bind limits)."""
    items = sorted({str(v) for v in values if v})
    if not items:
        return false()
    if len(items) <= chunk_size:
        return col.in_(items)
    return or_(
        *(col.in_(items[i : i + chunk_size]) for i in range(0, len(items), chunk_size))
    )


def runner_scope_project_clause(
    project_id_col,
    *,
    org_id: str = "",
    project_ids: tuple[str, ...] | list[str] = (),
) -> ColumnElement[bool] | None:
    """SQL equivalent of ``runner_scope_allows_project``. None means unrestricted."""
    oid = (org_id or "").strip()
    allowed = tuple(str(p).strip() for p in (project_ids or ()) if str(p).strip())
    if not oid and not allowed:
        return None
    parts: list[ColumnElement[bool]] = [
        project_id_col.is_not(None),
        project_id_col != "",
    ]
    if allowed:
        parts.append(in_clause_chunked(project_id_col, allowed))
    if oid:
        parts.append(
            project_id_col.in_(select(ProjectRow.id).where(ProjectRow.org_id == oid))
        )
    return and_(*parts)


def _pat_scope_project_clause(
    auth: AuthContext, project_id_col
) -> ColumnElement[bool] | None:
    if not (getattr(auth, "token_id", "") or "").strip():
        return None
    tok_proj = (getattr(auth, "token_project_id", "") or "").strip()
    tok_org = (getattr(auth, "token_org_id", "") or "").strip()
    if not tok_proj and not tok_org:
        return None
    parts: list[ColumnElement[bool]] = [
        project_id_col.is_not(None),
        project_id_col != "",
    ]
    if tok_proj:
        parts.append(project_id_col == tok_proj)
    if tok_org:
        parts.append(
            project_id_col.in_(
                select(ProjectRow.id).where(ProjectRow.org_id == tok_org)
            )
        )
    return and_(*parts)


def resource_visibility_clause(
    db: Session,
    auth: AuthContext,
    *,
    resource_type: str,
    id_col,
    project_id_col,
) -> ColumnElement[bool] | None:
    """Push ``can_access_resource`` visibility rules into a SQL ``WHERE`` clause.

    Returns ``None`` when the caller is an unrestricted platform admin (sees all rows,
    including legacy rows with empty/NULL ``project_id``), or a SQLAlchemy boolean
    expression (possibly ``false()``) otherwise.
    """
    rtype = (resource_type or "").strip().lower()
    if rtype not in RESOURCE_TYPES:
        return false()

    pat_clause = _pat_scope_project_clause(auth, project_id_col)

    if is_platform_admin(auth):
        return pat_clause

    if auth.kind == "user":
        allowed_projects = visible_project_filter(db, auth) or set()
        branches: list[ColumnElement[bool]] = []
        if allowed_projects:
            branches.append(in_clause_chunked(project_id_col, allowed_projects))
        has_any_acl = (
            db.scalar(
                select(ResourceAclRow.id)
                .where(
                    ResourceAclRow.resource_type == rtype,
                    ResourceAclRow.user_id == auth.user_id,
                )
                .limit(1)
            )
            is not None
        )
        if has_any_acl:
            acl_subq = select(ResourceAclRow.resource_id).where(
                ResourceAclRow.resource_type == rtype,
                ResourceAclRow.user_id == auth.user_id,
            )
            org_proj_subq = select(ProjectRow.id).where(
                ProjectRow.org_id.is_not(None),
                ProjectRow.org_id != "",
                ProjectRow.org_id.in_(
                    select(OrganizationMemberRow.org_id).where(
                        OrganizationMemberRow.user_id == auth.user_id
                    )
                ),
            )
            acl_branch: ColumnElement[bool] = and_(
                id_col.in_(acl_subq),
                project_id_col.in_(org_proj_subq),
            )
            if pat_clause is not None:
                acl_branch = and_(acl_branch, pat_clause)
            branches.append(acl_branch)
        if not branches:
            return false()
        return branches[0] if len(branches) == 1 else or_(*branches)

    if auth.kind == "runner":
        from autopilot_platform.core.constants import JobStatus
        from ..core.models import JobRow

        rid = (auth.runner_id or "").strip()
        write_ok = (JobStatus.CLAIMED.value, JobStatus.RUNNING.value)
        job_conds: list[ColumnElement[bool]] = []
        if rid:
            job_conds.append(JobRow.runner_id == rid)
            scope_clause = runner_scope_project_clause(
                JobRow.project_id,
                org_id=auth.org_id,
                project_ids=auth.project_ids,
            )
            if scope_clause is not None:
                job_conds.append(scope_clause)
        else:
            job_conds.append(JobRow.status.in_(write_ok))

        if rtype == "job":
            clause: ColumnElement[bool] = id_col.in_(
                select(JobRow.id).where(*job_conds)
            )
        elif rtype == "artifact":
            clause = id_col.in_(
                select(JobRow.artifact_id).where(
                    JobRow.artifact_id.is_not(None), *job_conds
                )
            )
        elif rtype == "app_build":
            clause = id_col.in_(
                select(JobRow.app_build_id).where(
                    JobRow.app_build_id.is_not(None), *job_conds
                )
            )
        else:
            return false()
        return and_(clause, pat_clause) if pat_clause is not None else clause

    return false()


# re-export helpers
__all__ = [
    "RESOURCE_TYPES",
    "acl_overfetch_limit",
    "assert_can_access_resource",
    "assert_can_manage_acl",
    "can_access_resource",
    "filter_resources_by_acl",
    "grant_acl",
    "has_acl",
    "in_clause_chunked",
    "list_acl",
    "resource_visibility_clause",
    "revoke_acl",
    "runner_can_access_assigned_resource",
    "runner_scope_project_clause",
    "window_after_acl",
]
