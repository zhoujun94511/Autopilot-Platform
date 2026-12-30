"""用户与制品服务。"""

from __future__ import annotations

from ..core import api_messages as msg

from pathlib import Path

# noinspection PyPackageRequirements
from sqlalchemy import delete, func, select, update
from sqlalchemy.exc import IntegrityError
# noinspection PyPackageRequirements
from sqlalchemy.orm import Session

from autopilot_platform.core.schemas import (
    USER_CREATE_DUTIES,
    ArtifactOut,
    LoginIn,
    TokenOut,
    UserCreate,
    UserOut,
    UserUpdate,
)

from ..auth import AuthContext
from ..core.models import (
    ApiTokenRow,
    ArtifactRow,
    DeviceRemoteParticipantRow,
    DeviceRemoteSessionRow,
    DeviceReservationRow,
    DeviceRow,
    OrganizationMemberRow,
    OrganizationRow,
    ProjectMemberRow,
    ProjectRow,
    RefreshTokenRow,
    ResourceAclRow,
    ScheduleRow,
    UserRow,
    db_get,
    new_id,
    utcnow,
)
from .cleanup import finish_storage_deletion, queue_storage_deletion, retry_storage_deletions
from ..authz.acl import assert_can_access_resource
from ..tenancy.organizations import _assert_org_member_role_change, _lock_org_membership
from ..tenancy.projects import (
    _assert_project_owner_retained,
    _lock_project_membership,
    assert_can_access_project,
    assert_can_write_project,
    is_platform_admin,
)
from ..core.security import hash_password, validate_password_policy, verify_password
from .storage import get_artifact_store


def user_to_out(row: UserRow) -> UserOut:
    return UserOut(
        id=row.id,
        username=row.username,
        role=row.role or "operator",
        disabled=bool(row.disabled),
        created_at=row.created_at,
    )


def login(db: Session, body: LoginIn) -> TokenOut:
    row = db.scalars(select(UserRow).where(UserRow.username == body.username)).first()
    if row is None or row.disabled or not verify_password(body.password, row.password_hash):
        raise PermissionError(msg.LOGIN_INVALID_CREDENTIALS)
    from ..identity.session_tokens import issue_session

    return issue_session(db, row)


def expand_create_duty(
    duty: str,
    *,
    org_id: str = "",
    project_id: str = "",
) -> tuple[str, str, str, str]:
    """duty → (平台角色, 组织角色, 项目 id, 项目角色)。空串表示这一层不写。"""
    d = (duty or "").strip()
    if d not in USER_CREATE_DUTIES:
        raise ValueError(msg.USER_CREATE_DUTY_INVALID)
    oid = (org_id or "").strip()
    pid = (project_id or "").strip()
    if d == "user":
        return "operator", "", "", ""
    if d == "sys_admin":
        return "admin", ("member" if oid else ""), "", ""
    if d == "org_member":
        if not oid:
            raise ValueError(msg.USER_CREATE_ORG_REQUIRED)
        return "operator", "member", "", ""
    if d == "org_admin":
        if not oid:
            raise ValueError(msg.USER_CREATE_ORG_REQUIRED)
        return "operator", "admin", "", ""
    if d in ("project_member", "project_owner", "project_viewer"):
        if not pid:
            raise ValueError(msg.USER_CREATE_PROJECT_REQUIRED)
        prole = {
            "project_member": "member",
            "project_owner": "owner",
            "project_viewer": "viewer",
        }[d]
        return "operator", "member", pid, prole
    raise ValueError(msg.USER_CREATE_DUTY_INVALID)


def _resolve_create_user_org_project(
    db: Session,
    auth: AuthContext | None,
    body: UserCreate,
) -> tuple[str, str, str, str, str]:
    """返回 (platform_role, org_id, org_role, project_id, project_role)。"""
    header_org = ((getattr(auth, "org_id", "") or "") if auth else "").strip()
    pid = (body.project_id or "").strip()
    platform_role, org_role, pid, prole = expand_create_duty(
        body.duty, org_id=header_org, project_id=pid
    )
    oid = header_org if org_role else ""
    if pid:
        proj = db.get(ProjectRow, pid)
        if proj is None:
            raise LookupError(msg.PROJECT_NOT_FOUND)
        poid = (getattr(proj, "org_id", None) or "").strip()
        if oid and poid and oid != poid:
            raise ValueError(msg.USER_CREATE_PROJECT_ORG_MISMATCH)
        if not oid:
            oid = poid
        if not oid:
            raise ValueError(msg.USER_CREATE_ORG_REQUIRED)
        org_role = org_role or "member"
    if oid:
        if db.get(OrganizationRow, oid) is None:
            raise LookupError(msg.ORG_NOT_FOUND)
    return platform_role, oid, org_role, pid, prole


def _assert_can_assign_on_create(
    db: Session,
    auth: AuthContext,
    *,
    org_id: str,
    org_role: str,
    project_id: str,
    project_role: str,
) -> None:
    from ..tenancy.organizations import assert_can_manage_org, org_member_role
    from ..authz.rbac import (
        can_assign_org_role,
        can_assign_project_role,
        org_admin_elevates_project,
    )

    if org_id:
        assert_can_manage_org(db, auth, org_id)
        if not is_platform_admin(auth):
            actor = org_member_role(db, auth.user_id, org_id)
            if not can_assign_org_role(actor, org_role or "member"):
                raise PermissionError(msg.ORG_ROLE_CANNOT_ELEVATE)
    if project_id:
        if is_platform_admin(auth):
            return
        mem = db.scalars(
            select(ProjectMemberRow).where(
                ProjectMemberRow.project_id == project_id,
                ProjectMemberRow.user_id == auth.user_id,
            )
        ).first()
        org_owns = org_admin_elevates_project(db, auth, project_id=project_id)
        if org_owns:
            actor_role = "owner"
        elif mem is not None and mem.role == "owner":
            actor_role = mem.role or "owner"
        else:
            raise PermissionError(msg.PROJECT_OWNER_ADMIN_ADD)
        want = project_role
        if (org_role or "member") in ("owner", "admin"):
            want = "owner"
        if not can_assign_project_role(actor_role, want):
            raise PermissionError(msg.PROJECT_ROLE_CANNOT_ELEVATE)


def create_user(db: Session, body: UserCreate, auth: AuthContext | None = None) -> UserOut:
    validate_password_policy(body.password)
    exists = db.scalars(select(UserRow).where(UserRow.username == body.username)).first()
    if exists is not None:
        raise LookupError(msg.AUTH_USERNAME_EXISTS.format(username=body.username))

    role, org_id, org_role, project_id, project_role = _resolve_create_user_org_project(
        db, auth, body
    )
    if (
        auth is not None
        and (getattr(auth, "role", "") or "") != "admin"
        and not org_id
        and not project_id
    ):
        raise PermissionError(msg.AUTH_ADMIN_REQUIRED)
    if auth is not None and (org_id or project_id):
        _assert_can_assign_on_create(
            db,
            auth,
            org_id=org_id,
            org_role=org_role,
            project_id=project_id,
            project_role=project_role,
        )

    row = UserRow(
        id=new_id(),
        username=body.username.strip(),
        password_hash=hash_password(body.password),
        role=role,
    )
    try:
        db.add(row)
        db.flush()
        if org_id:
            already = db.scalars(
                select(OrganizationMemberRow).where(
                    OrganizationMemberRow.org_id == org_id,
                    OrganizationMemberRow.user_id == row.id,
                )
            ).first()
            if already is None:
                db.add(
                    OrganizationMemberRow(
                        id=new_id(),
                        org_id=org_id,
                        user_id=row.id,
                        role=org_role or "member",
                    )
                )
            else:
                already.role = org_role or already.role
        if project_id:
            want = project_role or "member"
            if org_role in ("owner", "admin"):
                want = "owner"
            db.add(
                ProjectMemberRow(
                    id=new_id(),
                    project_id=project_id,
                    user_id=row.id,
                    role=want,
                )
            )
        db.commit()
    except IntegrityError:
        db.rollback()
        clash = db.scalars(
            select(UserRow).where(UserRow.username == body.username.strip())
        ).first()
        if clash is not None:
            raise LookupError(msg.AUTH_USERNAME_EXISTS.format(username=body.username)) from None
        raise
    except Exception:
        db.rollback()
        raise
    db.refresh(row)
    return user_to_out(row)


def list_users(
    db: Session,
    auth: AuthContext | None = None,
    *,
    page: int = 1,
    page_size: int = 50,
) -> tuple[list[UserOut], int]:
    from ..core.list_page import slice_page

    oid = ((getattr(auth, "org_id", "") or "") if auth else "").strip()
    if oid:
        uids = list(
            db.scalars(
                select(OrganizationMemberRow.user_id).where(OrganizationMemberRow.org_id == oid)
            ).all()
        )
        if not uids:
            return [], 0
        rows = list(
            db.scalars(
                select(UserRow).where(UserRow.id.in_(uids)).order_by(UserRow.username)
            ).all()
        )
    else:
        rows = list(db.scalars(select(UserRow).order_by(UserRow.username)).all())
    filtered = [user_to_out(r) for r in rows]
    size = max(1, min(200, int(page_size)))
    pg = max(1, int(page))
    return slice_page(filtered, page=pg, page_size=size)


def _release_user_active_resources(db: Session, user_id: str) -> list[str]:
    """吊销 refresh token、释放设备预占、关闭活跃远控会话；返回被关闭的远控 session_id 列表。"""
    now = utcnow()
    db.execute(
        update(RefreshTokenRow)
        .where(
            RefreshTokenRow.user_id == user_id,
            RefreshTokenRow.revoked.is_(False),
        )
        .values(revoked=True)
    )
    res_ids = list(
        db.scalars(
            select(DeviceReservationRow.id).where(
                DeviceReservationRow.user_id == user_id,
                DeviceReservationRow.status == "active",
            )
        ).all()
    )
    if res_ids:
        db.execute(
            update(DeviceReservationRow)
            .where(
                DeviceReservationRow.id.in_(res_ids),
                DeviceReservationRow.status == "active",
            )
            .values(status="released", released_at=now)
        )
        db.execute(
            update(DeviceRow)
            .where(DeviceRow.reservation_id.in_(res_ids))
            .values(reservation_id=None, updated_at=now)
        )
    active_session_ids = list(
        db.scalars(
            select(DeviceRemoteSessionRow.id).where(
                DeviceRemoteSessionRow.user_id == user_id,
                DeviceRemoteSessionRow.status.in_(("pending", "ready", "connected")),
            )
        ).all()
    )
    if active_session_ids:
        db.execute(
            update(DeviceRemoteSessionRow)
            .where(
                DeviceRemoteSessionRow.id.in_(active_session_ids),
                DeviceRemoteSessionRow.status.in_(("pending", "ready", "connected")),
            )
            .values(status="closed", closed_at=now)
        )
        db.execute(
            update(DeviceRemoteParticipantRow)
            .where(
                DeviceRemoteParticipantRow.session_id.in_(active_session_ids),
                DeviceRemoteParticipantRow.left_at.is_(None),
            )
            .values(status="left", left_at=now)
        )
    db.execute(
        update(DeviceRemoteParticipantRow)
        .where(
            DeviceRemoteParticipantRow.user_id == user_id,
            DeviceRemoteParticipantRow.left_at.is_(None),
        )
        .values(status="left", left_at=now)
    )
    return [str(sid) for sid in active_session_ids]


def _close_user_remote_sockets_best_effort(
    user_id: str, closed_session_ids: list[str]
) -> None:
    import asyncio
    import inspect

    try:
        from ..services.remote.hub import get_remote_socket_hub

        hub = get_remote_socket_hub()
        for sid in closed_session_ids:
            hub.notify_and_close_session(
                sid,
                {"type": "session.closed", "session_id": sid, "reason": "user_revoked"},
                code=4401,
            )
        closer = getattr(hub, "close_user_sockets", None)
        if callable(closer):
            res = closer(user_id)
            if inspect.isawaitable(res):
                try:
                    loop = asyncio.get_running_loop()
                    loop.create_task(res)  # type: ignore[arg-type]
                except RuntimeError:
                    asyncio.run(res)  # type: ignore[arg-type]
    except Exception:  # noqa: BLE001
        pass


def update_user(
    db: Session, user_id: str, body: UserUpdate, auth: AuthContext
) -> UserOut:
    if not is_platform_admin(auth):
        raise PermissionError(msg.AUTH_ADMIN_REQUIRED)
    row = db_get(db, UserRow, user_id)
    if row is None:
        raise LookupError(msg.AUTH_USER_NOT_FOUND)
    new_role = body.role.strip() if body.role is not None else (row.role or "operator")
    if body.role is not None and new_role not in ("admin", "operator"):
        raise ValueError(msg.AUTH_ROLE_ADMIN_OR_OPERATOR)
    new_disabled = bool(body.disabled) if body.disabled is not None else bool(row.disabled)
    was_active_admin = (row.role or "") == "admin" and not bool(row.disabled)
    if was_active_admin and (new_role != "admin" or new_disabled):
        other_admin = db.scalar(
            select(UserRow.id)
            .where(
                UserRow.role == "admin",
                UserRow.disabled.is_(False),
                UserRow.id != row.id,
            )
            .limit(1)
        )
        if other_admin is None:
            raise ValueError("不能降级或禁用最后一个活跃的平台管理员")
    if body.password is not None:
        validate_password_policy(body.password)
        row.password_hash = hash_password(body.password)
        from ..identity.session_tokens import revoke_all_refresh_tokens

        revoke_all_refresh_tokens(db, row.id)
    if body.role is not None:
        row.role = new_role
    closed_sessions: list[str] = []
    disabling = False
    if body.disabled is not None:
        row.disabled = new_disabled
        if row.disabled:
            disabling = True
            closed_sessions = _release_user_active_resources(db, str(row.id))
    db.commit()
    db.refresh(row)
    if disabling:
        _close_user_remote_sockets_best_effort(str(row.id), closed_sessions)
    return user_to_out(row)


def delete_user(db: Session, user_id: str, auth: AuthContext) -> None:
    if auth.user_id == user_id:
        raise ValueError(msg.AUTH_CANNOT_DELETE_SELF)

    org_memberships = select(OrganizationMemberRow).where(OrganizationMemberRow.user_id == user_id)
    project_memberships = select(ProjectMemberRow).where(ProjectMemberRow.user_id == user_id)
    org_ids = {member.org_id for member in db.scalars(org_memberships)}
    project_ids = {member.project_id for member in db.scalars(project_memberships)}
    # Use the same locks as individual membership updates, in a stable order.
    for org_id in sorted(org_ids):
        _lock_org_membership(db, org_id)
    for project_id in sorted(project_ids):
        _lock_project_membership(db, project_id)
    user_query = select(UserRow).where(UserRow.id == user_id)
    if db.get_bind().dialect.name == "sqlite":
        db.execute(update(UserRow).where(UserRow.id == user_id).values(disabled=UserRow.disabled))
    else:
        # Prevent new foreign-key references while the account is being removed.
        user_query = user_query.with_for_update()
    row = db.scalar(user_query)
    if row is None:
        raise LookupError(msg.AUTH_USER_NOT_FOUND)

    org_members = list(db.scalars(org_memberships.execution_options(populate_existing=True)))
    project_members = list(db.scalars(project_memberships.execution_options(populate_existing=True)))
    if (any(member.org_id not in org_ids for member in org_members)
            or any(member.project_id not in project_ids for member in project_members)):
        raise ValueError("用户的组织或项目成员关系刚刚变更，请重试。")
    for member in org_members:
        _assert_org_member_role_change(db, auth, member, None)
    for member in project_members:
        _assert_project_owner_retained(db, member, None)

    closed_sessions = _release_user_active_resources(db, user_id)
    db.execute(
        update(ScheduleRow).where(ScheduleRow.creator_user_id == user_id)
        .values(enabled=False, next_run_at=None)
    )
    # Remove foreign-key dependents before deleting the account in the same transaction.
    for model in (RefreshTokenRow, ApiTokenRow, ProjectMemberRow, OrganizationMemberRow, ResourceAclRow):
        db.execute(delete(model).where(model.user_id == user_id))
    db.delete(row)
    db.commit()
    _close_user_remote_sockets_best_effort(user_id, closed_sessions)


def artifact_to_out(row: ArtifactRow, *, reused: bool = False) -> ArtifactOut:
    import json

    warnings: list[str] = []
    errors: list[str] = []
    required_runtime_version = ""
    try:
        notes = json.loads(getattr(row, "manifest_notes_json", None) or "[]")
        if isinstance(notes, dict):
            warnings = [str(x) for x in (notes.get("warnings") or [])]
            errors = [str(x) for x in (notes.get("errors") or [])]
            required_runtime_version = str(
                notes.get("required_runtime_version") or ""
            ).strip()
        elif isinstance(notes, list):
            warnings = [str(x) for x in notes]
    except (TypeError, ValueError, json.JSONDecodeError):
        pass
    return ArtifactOut(
        id=row.id,
        name=row.name or "",
        filename=row.filename or "",
        size_bytes=int(row.size_bytes or 0),
        uploaded_by=row.uploaded_by or "",
        project_id=row.project_id or "",
        created_at=row.created_at,
        manifest_status=getattr(row, "manifest_status", "") or "",
        manifest_version=getattr(row, "manifest_version", "") or "",
        required_runtime_version=required_runtime_version,
        manifest_warnings=warnings,
        manifest_errors=errors,
        sha256=str(getattr(row, "sha256", "") or ""),
        reused=reused,
    )


def list_artifact_entries(row: ArtifactRow) -> list[dict[str, str]]:
    """从已解压目录或 zip 列出可执行入口。"""
    import os

    from autopilot_platform.core.entries import list_runnable_entries, list_runnable_entries_in_zip

    extract = (row.extract_path or "").strip()
    if extract and os.path.isdir(extract):
        return list_runnable_entries(extract)
    stored = (row.stored_path or "").strip()
    if not stored:
        raise FileNotFoundError(msg.ARTIFACT_STORAGE_MISSING)
    path = get_artifact_store().resolve_zip_path(stored)
    return list_runnable_entries_in_zip(str(path))


def _artifact_tree_sha256(extract_path: str) -> str:
    """解压目录的内容哈希，排除 manifest.json 及 authoring 旁路文件。"""
    root = Path(extract_path or "")
    if not root.is_dir():
        return ""
    from .artifact_manifest import (
        compute_artifact_content_sha256,
        find_manifest_path,
        is_excluded_manifest_file,
    )

    manifest = find_manifest_path(str(root))
    base = root.resolve()
    has_payload = any(
        path.is_file()
        and not is_excluded_manifest_file(path, manifest_path=manifest)
        and not any(part.startswith(".") for part in path.resolve().relative_to(base).parts)
        for path in base.rglob("*")
    )
    if not has_payload:
        return ""
    return compute_artifact_content_sha256(root, manifest_path=manifest)


def _find_authoring_release_file(extract_path: str) -> Path | None:
    root = Path(extract_path or "")
    if not root.is_dir():
        return None
    direct = root / "_authoring_release.json"
    if direct.is_file():
        return direct
    try:
        children = [c for c in root.iterdir() if c.is_dir() and not c.name.startswith(".")]
    except OSError:
        return None
    if len(children) == 1:
        nested = children[0] / "_authoring_release.json"
        if nested.is_file():
            return nested
    return None


def _existing_required_runtime_version(row: ArtifactRow) -> str:
    import json

    try:
        notes = json.loads(getattr(row, "manifest_notes_json", None) or "[]")
        if isinstance(notes, dict):
            return str(notes.get("required_runtime_version") or "").strip()
    except (TypeError, ValueError, json.JSONDecodeError):
        pass
    return ""


def _should_refresh_existing_artifact(
    existing: ArtifactRow,
    *,
    new_extract_path: str,
    new_status: str,
    new_version: str,
    new_req_runtime: str,
) -> bool:
    if new_status == "invalid":
        return False
    old_status = (getattr(existing, "manifest_status", "") or "").strip()
    old_version = (getattr(existing, "manifest_version", "") or "").strip()
    old_req_runtime = _existing_required_runtime_version(existing)
    if new_status == "valid":
        if old_status != "valid":
            return True
        if new_req_runtime and new_req_runtime != old_req_runtime:
            return True
        if new_version and new_version != old_version:
            return True
    new_rel = _find_authoring_release_file(new_extract_path)
    if new_rel is not None:
        old_rel = _find_authoring_release_file(str(existing.extract_path or ""))
        if old_rel is None:
            return True
        try:
            if new_rel.read_bytes() != old_rel.read_bytes():
                return True
        except OSError:
            return True
    return False


class ArtifactQuotaExceeded(ValueError):
    """Per-project artifact quota (count / total size) would be exceeded."""


def _assert_artifact_project_quota(db: Session, project_id: str, incoming_bytes: int) -> None:
    from ..core.settings import artifact_project_max_count, artifact_project_max_mb

    pid = (project_id or "").strip()
    if not pid:
        return
    max_n = artifact_project_max_count()
    if max_n > 0:
        n = db.scalar(select(func.count()).select_from(ArtifactRow).where(ArtifactRow.project_id == pid))
        if int(n or 0) >= max_n:
            raise ArtifactQuotaExceeded(
                f"Project artifact count limit reached: {max_n} (MC_ARTIFACT_PROJECT_MAX_COUNT)"
            )
    max_mb = artifact_project_max_mb()
    if max_mb > 0:
        total = db.scalar(
            select(func.coalesce(func.sum(ArtifactRow.size_bytes), 0)).where(ArtifactRow.project_id == pid)
        )
        if int(total or 0) + int(incoming_bytes) > max_mb * 1024 * 1024:
            raise ArtifactQuotaExceeded(
                f"Project artifact size limit exceeded: {max_mb} MB (MC_ARTIFACT_PROJECT_MAX_MB)"
            )


def save_artifact_zip(
    db: Session,
    *,
    upload_name: str,
    data: bytes | None = None,
    source_path: str | Path | None = None,
    display_name: str,
    uploaded_by: str,
    project_id: str = "",
    auth: AuthContext | None = None,
) -> ArtifactOut:
    import json

    source = Path(source_path) if source_path else None
    size_bytes = source.stat().st_size if source is not None and source.is_file() else len(data or b"")
    if size_bytes <= 0:
        raise ValueError(msg.UPLOAD_EMPTY)
    from ..core.settings import artifact_max_mb, require_artifact_manifest

    max_mb = artifact_max_mb()
    if max_mb > 0 and size_bytes > max_mb * 1024 * 1024:
        raise ValueError(f"文件过大：上限 {max_mb} MB（MC_ARTIFACT_MAX_MB）")
    pid = (project_id or "").strip()
    if auth is not None:
        assert_can_write_project(db, auth, pid)
    _assert_artifact_project_quota(db, pid, size_bytes)
    aid = new_id()
    store = get_artifact_store()
    if source is not None:
        stored_uri, extract_path = store.put_zip_path(aid, source)
    else:
        stored_uri, extract_path = store.put_zip(aid, data or b"")

    # 先校验 ArtifactManifest（避免 MC_REQUIRE_ARTIFACT_MANIFEST=1 时借旧制品去重绕过，
    # 并允许新上传补齐 manifest / required_runtime_version / _authoring_release.json）
    try:
        from .artifact_manifest import validate_artifact_manifest

        result = validate_artifact_manifest(extract_path or "", expected_project_id=pid)
        manifest_status = str(result.get("status") or "")
        manifest_version = str(result.get("artifact_version") or "")
        required_runtime_ver = str(result.get("required_runtime_version") or "").strip()
        manifest_notes_json = json.dumps(
            {
                "warnings": result.get("warnings") or [],
                "errors": result.get("errors") or [],
                "path": result.get("path") or "",
                "required_runtime_version": required_runtime_ver,
            },
            ensure_ascii=False,
        )
    except Exception as exc:  # noqa: BLE001
        result = {
            "status": "invalid",
            "warnings": [],
            "errors": [f"manifest 校验异常: {exc}"],
        }
        manifest_status = "invalid"
        manifest_version = ""
        required_runtime_ver = ""
        manifest_notes_json = json.dumps(
            {"warnings": [], "errors": result["errors"]},
            ensure_ascii=False,
        )

    if require_artifact_manifest() and manifest_status != "valid":
        try:
            store.delete(aid, stored_uri)
        except (OSError, RuntimeError, ValueError, TypeError):
            pass
        detail_bits = list(result.get("errors") or []) if isinstance(result, dict) else []
        if not detail_bits and isinstance(result, dict):
            detail_bits = list(result.get("warnings") or [])
        detail = "; ".join(str(x) for x in detail_bits[:5]) or (
            manifest_status or "missing"
        )
        raise ValueError(msg.ARTIFACT_MANIFEST_REQUIRED.format(detail=detail))

    # 按解压后的文件内容去重。zip 时间戳每次打包都会变，按压缩包字节哈希对不上同一工程。
    sha = _artifact_tree_sha256(extract_path)
    uploader = (uploaded_by or "").strip()
    dedup_stmt = select(ArtifactRow).where(
        ArtifactRow.sha256 == sha,
        ArtifactRow.project_id == pid,
    )
    if not pid:
        dedup_stmt = dedup_stmt.where(ArtifactRow.uploaded_by == uploader)
    existing = db.scalars(dedup_stmt.order_by(ArtifactRow.created_at.desc())).first()
    if existing is not None and sha:
        if auth is not None:
            try:
                assert_can_access_resource(
                    db,
                    auth,
                    resource_type="artifact",
                    resource_id=str(existing.id),
                    project_id=str(existing.project_id or ""),
                    owner_username=str(existing.uploaded_by or ""),
                )
            except Exception:
                try:
                    store.delete(aid, stored_uri)
                except (OSError, RuntimeError, ValueError, TypeError):
                    pass
                raise
        if _should_refresh_existing_artifact(
            existing,
            new_extract_path=extract_path or "",
            new_status=manifest_status,
            new_version=manifest_version,
            new_req_runtime=required_runtime_ver,
        ):
            existing_id = str(existing.id)
            has_active = _artifact_has_active_references(db, existing_id)
            if has_active and str(getattr(existing, "sha256", "") or "") == sha:
                # 活动任务/计划正在使用且内容哈希一致：禁止原地覆盖磁盘 zip/解压目录
                try:
                    store.delete(aid, stored_uri)
                except (OSError, RuntimeError, ValueError, TypeError):
                    pass
                if manifest_status == "valid" or not (existing.manifest_status or "").strip():
                    existing.manifest_status = manifest_status
                    existing.manifest_version = manifest_version
                    existing.manifest_notes_json = manifest_notes_json
                    db.commit()
                    db.refresh(existing)
                return artifact_to_out(existing, reused=True)
            # Write/swap the refreshed zip atomically BEFORE removing any old/temp storage
            # so a failed write or concurrent download never corrupts the existing artifact.
            try:
                if source is not None:
                    refreshed_uri, refreshed_extract = store.put_zip_path(existing_id, source)
                else:
                    refreshed_uri, refreshed_extract = store.put_zip(existing_id, data or b"")
            except BaseException:
                try:
                    store.delete(aid, stored_uri)
                except (OSError, RuntimeError, ValueError, TypeError):
                    pass
                raise
            try:
                store.delete(aid, stored_uri)
            except (OSError, RuntimeError, ValueError, TypeError):
                pass
            existing.stored_path = refreshed_uri
            existing.extract_path = refreshed_extract
            existing.size_bytes = size_bytes
            if upload_name:
                existing.filename = upload_name
            if manifest_status == "valid" or not (existing.manifest_status or "").strip():
                existing.manifest_status = manifest_status
                existing.manifest_version = manifest_version
                existing.manifest_notes_json = manifest_notes_json
            db.commit()
            db.refresh(existing)
            return artifact_to_out(existing, reused=True)
        try:
            store.delete(aid, stored_uri)
        except (OSError, RuntimeError, ValueError, TypeError):
            pass
        return artifact_to_out(existing, reused=True)

    row = ArtifactRow(
        id=aid,
        name=(display_name or Path(upload_name).stem or aid).strip(),
        filename=upload_name or "project.zip",
        stored_path=stored_uri,
        extract_path=extract_path,
        size_bytes=size_bytes,
        uploaded_by=uploaded_by or "",
        project_id=pid,
        sha256=sha,
        manifest_status=manifest_status,
        manifest_version=manifest_version,
        manifest_notes_json=manifest_notes_json,
    )

    db.add(row)
    try:
        db.commit()
    except Exception:
        db.rollback()
        try:
            store.delete(aid, stored_uri)
        except (OSError, RuntimeError, ValueError, TypeError):
            pass
        raise
    db.refresh(row)
    return artifact_to_out(row)


def list_artifacts(
    db: Session,
    *,
    page: int = 1,
    page_size: int = 50,
    project_id: str = "",
    auth: AuthContext | None = None,
) -> tuple[list[ArtifactOut], int]:
    from ..authz.acl import resource_visibility_clause
    from ..services.shared.pagination import paginate

    pid = (project_id or "").strip()
    stmt = select(ArtifactRow).order_by(ArtifactRow.created_at.desc())
    if auth and auth.org_id:
        stmt = stmt.where(ArtifactRow.project_id.in_(select(ProjectRow.id).where(ProjectRow.org_id == auth.org_id)))
    if pid:
        if auth is not None:
            assert_can_access_project(db, auth, pid)
        stmt = stmt.where(ArtifactRow.project_id == pid)
    size = max(1, min(200, int(page_size)))
    pg = max(1, int(page))
    if not pid and auth is not None:
        vis = resource_visibility_clause(
            db,
            auth,
            resource_type="artifact",
            id_col=ArtifactRow.id,
            project_id_col=ArtifactRow.project_id,
        )
        if vis is not None:
            stmt = stmt.where(vis)
    rows, total = paginate(db, stmt, page=pg, page_size=size)
    return [artifact_to_out(r) for r in rows], total


def get_artifact(db: Session, artifact_id: str) -> ArtifactRow | None:
    return db_get(db, ArtifactRow, artifact_id)


def _artifact_has_active_references(db: Session, artifact_id: str) -> bool:
    from autopilot_platform.core.constants import JobStatus
    from ..core.models import DeviceRow, JobRow

    active = (
        JobStatus.PENDING.value,
        JobStatus.CLAIMED.value,
        JobStatus.RUNNING.value,
    )
    has_active_job = db.scalar(
        select(
            select(JobRow.id)
            .where(
                JobRow.artifact_id == artifact_id,
                JobRow.status.in_(active),
            )
            .exists()
        )
    )
    if has_active_job:
        return True
    has_busy_cancelled = db.scalar(
        select(
            select(DeviceRow.id)
            .join(JobRow, DeviceRow.busy_job_id == JobRow.id)
            .where(
                JobRow.artifact_id == artifact_id,
                JobRow.status == JobStatus.CANCELLED.value,
            )
            .exists()
        )
    )
    if has_busy_cancelled:
        return True
    return bool(
        db.scalar(
            select(
                select(ScheduleRow.id)
                .where(
                    ScheduleRow.artifact_id == artifact_id,
                    ScheduleRow.enabled.is_(True),
                )
                .exists()
            )
        )
    )


def delete_artifact(db: Session, artifact_id: str, auth: AuthContext | None = None) -> bool:
    row = db_get(db, ArtifactRow, artifact_id)
    if row is None:
        raise LookupError(msg.ARTIFACT_NOT_FOUND)
    if auth is not None:
        assert_can_access_resource(
            db,
            auth,
            resource_type="artifact",
            resource_id=str(row.id),
            project_id=str(row.project_id or ""),
            owner_username=str(row.uploaded_by or ""),
            need_write=True,
        )
    if _artifact_has_active_references(db, artifact_id):
        raise ValueError("制品仍被活动任务或已启用计划引用，不能删除")
    item = queue_storage_deletion(db, row)
    db.commit()
    return finish_storage_deletion(db, item)


def purge_artifacts(
    db: Session,
    *,
    older_than_days: int | None = None,
) -> tuple[int, int]:
    """删除早于 N 天的制品；返回 (deleted, days_used)。"""
    from datetime import timedelta

    from ..core.models import utcnow
    from ..core.settings import artifact_retention_days

    retry_storage_deletions(db, "artifact")
    days = artifact_retention_days() if older_than_days is None else max(0, int(older_than_days))
    if days <= 0:
        return 0, days
    cutoff = utcnow() - timedelta(days=days)
    rows = list(
        db.scalars(select(ArtifactRow).where(ArtifactRow.created_at < cutoff)).all()
    )
    rows = [row for row in rows if not _artifact_has_active_references(db, str(row.id))]
    items = [queue_storage_deletion(db, row) for row in rows]
    db.commit()
    return sum(finish_storage_deletion(db, item) for item in items), days
