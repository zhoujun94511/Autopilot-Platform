"""Logical case services."""
from __future__ import annotations
import uuid
from datetime import datetime, timezone
from typing import Any, cast
from sqlalchemy import or_, select
from sqlalchemy.orm import Session
from sqlalchemy.orm.exc import StaleDataError
from autopilot_platform.platform.auth import AuthContext
from autopilot_platform.platform.design.design_models import LogicalCaseRow, new_id
from autopilot_platform.platform.design.design_schemas import LogicalCaseCreate, LogicalCaseOut, LogicalCaseUpdate
from autopilot_platform.platform.core.models import db_get
from autopilot_platform.platform.services.shared.pagination import apply_sort, clamp_page, paginate, sort_column
from autopilot_platform.platform.services.shared.actors import actor as _actor
from autopilot_platform.platform.services.design.cases.mapping import _case_out, _ensure_intent_steps
from autopilot_platform.platform.services.design.cases.webhooks import _fire_approved_webhook
from autopilot_platform.platform.services.design import access as design_access

_CASE_SORT = {'updated_at': LogicalCaseRow.updated_at, 'created_at': LogicalCaseRow.created_at, 'title': LogicalCaseRow.title, 'priority': LogicalCaseRow.priority}

def create_logical_case(db: Session, body: LogicalCaseCreate, auth: AuthContext) -> LogicalCaseOut:
    if not body.logical_steps and (not body.intent_steps):
        raise ValueError('logical_steps / intent_steps 不能同时为空')
    intents = _ensure_intent_steps(body)
    if not body.logical_steps:
        body.logical_steps = [str(s.get('text') or s.get('target') or '') for s in intents]
    row = LogicalCaseRow(id=new_id(), project_id=body.project_id.strip(), case_key=(body.case_key or f'LC-{uuid.uuid4().hex[:8]}').strip(), revision_id=uuid.uuid4().hex, title=body.title.strip(), description=body.description or '', priority=body.priority or 'P2', test_type=body.test_type or '', module=body.module or '', review_status=body.review_status, automatability=body.automatability, automation_status=body.automation_status if body.automation_status else 'INTENT_READY' if intents else 'LOGICAL_ONLY', created_by=_actor(auth))
    row.preconditions = body.preconditions
    row.logical_steps = body.logical_steps
    row.intent_steps = intents
    row.expected_results = body.expected_results
    row.tags = body.tags
    row.source_requirement_ids = body.source_requirement_ids
    row.generation_metadata = body.generation_metadata
    db.add(row)
    db.commit()
    db.refresh(row)
    out = _case_out(row)
    if str(row.review_status or '') == 'APPROVED':
        _fire_approved_webhook(out)
    return out

def query_logical_cases(db: Session, *, project_id: str | None=None, project_ids: list[str] | None=None, review_status: str | None=None, automation_status: str | None=None, q: str | None=None, sort_by: str | None=None, order: str='desc', page: int | None=None, page_size: int | None=None) -> tuple[list[LogicalCaseOut], int, int | None, int]:
    """返回 (items, total, page, page_size)。page=None 时返回全量过滤结果。"""
    page_n, size = clamp_page(page, page_size)
    stmt = select(LogicalCaseRow)
    if project_ids is not None:
        if not project_ids:
            return [], 0, page_n, size
        stmt = stmt.where(LogicalCaseRow.project_id.in_(project_ids))
    elif project_id:
        stmt = stmt.where(LogicalCaseRow.project_id == project_id.strip())
    if review_status:
        stmt = stmt.where(LogicalCaseRow.review_status == review_status.strip())
    if automation_status:
        stmt = stmt.where(LogicalCaseRow.automation_status == automation_status.strip())
    term = (q or '').strip()
    if term:
        like = f'%{term}%'
        stmt = stmt.where(or_(LogicalCaseRow.title.ilike(like), LogicalCaseRow.case_key.ilike(like), LogicalCaseRow.description.ilike(like)))
    col = sort_column(_CASE_SORT, sort_by, 'updated_at')
    stmt = apply_sort(stmt, col, order=order)
    rows, total = paginate(db, stmt, page=page_n, page_size=size)
    return [_case_out(r) for r in rows], total, page_n, size

def list_logical_cases(db: Session, *, project_id: str | None=None, project_ids: list[str] | None=None, review_status: str | None=None, automation_status: str | None=None) -> list[LogicalCaseOut]:
    items, _, _, _ = query_logical_cases(db, project_id=project_id, project_ids=project_ids, review_status=review_status, automation_status=automation_status, page=None)
    return items

def get_logical_case(db: Session, case_id: str) -> LogicalCaseOut:
    row = db_get(db, LogicalCaseRow, case_id)
    if row is None:
        raise LookupError('逻辑用例不存在')
    return _case_out(row)

class RevisionConflict(ValueError):
    pass


_TERMINAL_AUTOMATION_STATUSES = frozenset({'PUBLISHED', 'DEPRECATED'})


def _norm_str_list_semantic(items: Any) -> list[str]:
    return [str(x).strip() for x in (items or []) if str(x).strip()]


def _norm_intent_steps_semantic(
    raw_steps: Any,
    *,
    fallback_logical: list[str] | None = None,
    fallback_expected: list[str] | None = None,
) -> list[dict[str, str]]:
    from autopilot_platform.platform.design.intent_normalize import texts_to_intent_steps

    source = list(raw_steps or [])
    if not source and fallback_logical:
        source = texts_to_intent_steps(fallback_logical, fallback_expected)
    out: list[dict[str, str]] = []
    for idx, item in enumerate(source, start=1):
        if hasattr(item, 'model_dump'):
            d = item.model_dump()
        elif isinstance(item, dict):
            d = item
        else:
            d = dict(item)
        action = str(d.get('action') or 'custom').strip().lower() or 'custom'
        target = str(d.get('target') or '').strip()
        text = str(d.get('text') or target or '').strip()
        value = str(d.get('value') or '').strip()
        channel = str(d.get('channel') or 'ui').strip().lower()
        if channel not in ('ui', 'http', 'auto'):
            channel = 'ui'
        platform_hint = str(d.get('platform_hint') or 'any').strip() or 'any'
        expected_result = (
            str(d.get('expected_result') or '').strip() if action == 'assert' else ''
        )
        sid = str(d.get('id') or f's{idx}').strip() or f's{idx}'
        out.append(
            {
                'id': sid,
                'action': action,
                'target': target,
                'value': value,
                'channel': channel,
                'platform_hint': platform_hint,
                'expected_result': expected_result,
                'text': text,
            }
        )
    return out


def _case_content_changed(row: LogicalCaseRow, data: dict[str, Any]) -> bool:
    for key in ('title', 'description'):
        if key in data and data[key] is not None:
            if str(data[key]).strip() != str(getattr(row, key) or '').strip():
                return True
    for key in ('preconditions', 'logical_steps', 'expected_results', 'source_requirement_ids'):
        if key in data and data[key] is not None:
            if _norm_str_list_semantic(data[key]) != _norm_str_list_semantic(getattr(row, key)):
                return True
    if 'intent_steps' in data and data['intent_steps'] is not None:
        incoming_intents = _norm_intent_steps_semantic(data['intent_steps'])
        existing_intents = _norm_intent_steps_semantic(
            row.intent_steps,
            fallback_logical=row.logical_steps,
            fallback_expected=row.expected_results,
        )
        if incoming_intents != existing_intents:
            return True
    return False


def _derive_logical_steps_from_intents(intents: list[dict[str, Any]]) -> list[str]:
    derived: list[str] = []
    for s in intents:
        text = str(
            s.get('text')
            or s.get('intent')
            or s.get('target')
            or s.get('action')
            or ''
        ).strip()
        if text:
            derived.append(text)
    return derived


def update_logical_case(db: Session, case_id: str, body: LogicalCaseUpdate, auth: AuthContext) -> LogicalCaseOut:
    from types import SimpleNamespace

    row = db_get(db, LogicalCaseRow, case_id)
    if row is None:
        raise LookupError('逻辑用例不存在')
    prev_review = str(row.review_status or '')
    prev_auto = str(row.automation_status or '').strip()
    data = body.model_dump(exclude_unset=True)
    if body.expected_revision_id is not None and body.expected_revision_id != row.revision_id:
        raise RevisionConflict('用例内容已更新，请重新加载后操作')
    if body.automation_status and row.requires_versioned_evidence and not body.expected_revision_id:
        raise RevisionConflict('此用例已经修订，更新自动化状态需要提供执行版本')
    content_changed = _case_content_changed(row, data)
    if (
        'automation_status' in data
        and data['automation_status'] is not None
        and prev_auto in _TERMINAL_AUTOMATION_STATUSES
    ):
        next_auto = str(data['automation_status']).strip()
        explicit_review = 'review_status' in data and data['review_status'] is not None
        lifecycle_transition = next_auto in _TERMINAL_AUTOMATION_STATUSES
        if next_auto != prev_auto and not (content_changed or explicit_review or lifecycle_transition):
            raise ValueError(
                f'当前自动化状态为 {prev_auto}，不能仅通过 automation_status 覆盖为 {next_auto}'
            )

    raw_logical = data.get('logical_steps')
    raw_intents = data.get('intent_steps')
    if raw_logical is not None or raw_intents is not None:
        patched_logical = (
            _norm_str_list_semantic(raw_logical) if raw_logical is not None else []
        )
        patched_intents = (
            [
                s
                if isinstance(s, dict)
                else s.model_dump()
                if hasattr(s, 'model_dump')
                else dict(s)
                for s in raw_intents
            ]
            if raw_intents is not None
            else []
        )
        if raw_logical is not None and raw_intents is None and not patched_logical:
            raise ValueError('logical_steps / intent_steps 不能同时为空')
        if raw_intents is not None and raw_logical is None and not patched_intents:
            raise ValueError('logical_steps / intent_steps 不能同时为空')
        if raw_logical is not None and raw_intents is not None and not patched_logical and not patched_intents:
            raise ValueError('logical_steps / intent_steps 不能同时为空')

    for key in ('title', 'description', 'priority', 'test_type', 'module', 'review_status', 'automatability', 'automation_status'):
        if key in data and data[key] is not None:
            setattr(row, key, data[key])
    if 'preconditions' in data and data['preconditions'] is not None:
        row.preconditions = data['preconditions']
    if 'expected_results' in data and data['expected_results'] is not None:
        row.expected_results = data['expected_results']
    if raw_logical is not None and raw_intents is None:
        row.logical_steps = list(raw_logical)
        row.intent_steps = _ensure_intent_steps(
            cast(
                LogicalCaseCreate,
                SimpleNamespace(
                    intent_steps=[],
                    logical_steps=row.logical_steps,
                    expected_results=row.expected_results,
                ),
            )
        )
    elif raw_intents is not None and raw_logical is None:
        norm_intents = [
            s
            if isinstance(s, dict)
            else s.model_dump()
            if hasattr(s, 'model_dump')
            else dict(s)
            for s in raw_intents
        ]
        derived_logical = _derive_logical_steps_from_intents(norm_intents)
        if not norm_intents and not derived_logical:
            raise ValueError('logical_steps / intent_steps 不能同时为空')
        row.intent_steps = norm_intents
        row.logical_steps = derived_logical
        if row.intent_steps and row.automation_status in ('LOGICAL_ONLY', ''):
            row.automation_status = 'INTENT_READY'
    elif raw_logical is not None and raw_intents is not None:
        norm_intents = [
            s
            if isinstance(s, dict)
            else s.model_dump()
            if hasattr(s, 'model_dump')
            else dict(s)
            for s in raw_intents
        ]
        lsteps = list(raw_logical)
        if not _norm_str_list_semantic(lsteps) and norm_intents:
            lsteps = _derive_logical_steps_from_intents(norm_intents)
        elif _norm_str_list_semantic(lsteps) and not norm_intents:
            norm_intents = _ensure_intent_steps(
                cast(
                    LogicalCaseCreate,
                    SimpleNamespace(
                        intent_steps=[],
                        logical_steps=lsteps,
                        expected_results=row.expected_results,
                    ),
                )
            )
        row.logical_steps = lsteps
        row.intent_steps = norm_intents
        if row.intent_steps and row.automation_status in ('LOGICAL_ONLY', ''):
            row.automation_status = 'INTENT_READY'
    if not row.logical_steps and not row.intent_steps:
        raise ValueError('logical_steps / intent_steps 不能同时为空')
    if 'tags' in data and data['tags'] is not None:
        row.tags = data['tags']
    if 'source_requirement_ids' in data and data['source_requirement_ids'] is not None:
        row.source_requirement_ids = data['source_requirement_ids']
    if 'generation_metadata' in data and data['generation_metadata'] is not None:
        row.generation_metadata = data['generation_metadata']
    explicit_review = 'review_status' in data and data['review_status'] is not None
    if content_changed:
        row.revision_id = uuid.uuid4().hex
        row.requires_versioned_evidence = True
        if not explicit_review:
            row.review_status = 'AI_DRAFT'
        row.automation_status = 'PENDING_VERIFY'
    row.updated_at = datetime.now(timezone.utc)
    _ = auth
    try:
        db.commit()
    except StaleDataError as exc:
        db.rollback()
        raise RevisionConflict('用例内容已更新，请重新加载后操作') from exc
    db.refresh(row)
    out = _case_out(row)
    if str(row.review_status or '') == 'APPROVED' and prev_review != 'APPROVED':
        _fire_approved_webhook(out)
    return out

def delete_logical_case(db: Session, case_id: str, auth: AuthContext) -> None:
    row = db_get(db, LogicalCaseRow, (case_id or '').strip())
    if row is None:
        raise LookupError('逻辑用例不存在')
    design_access.ensure_row_project_write(db, auth, row.project_id)
    db.delete(row)
    db.commit()

def batch_delete_logical_cases(db: Session, case_ids: list[str], auth: AuthContext) -> dict[str, Any]:
    """批量删除逻辑用例：批量查询 + 权限校验 + 单次提交。"""
    ids = [str(x).strip() for x in case_ids or [] if str(x).strip()]
    if not ids:
        raise ValueError('case_ids 不能为空')
    unique_ids = list(dict.fromkeys(ids))
    rows = list(
        db.scalars(
            select(LogicalCaseRow).where(LogicalCaseRow.id.in_(unique_ids))
        ).all()
    )
    rows_by_id = {str(r.id): r for r in rows}
    checked_projects: set[str] = set()
    for row in rows_by_id.values():
        pid = str(row.project_id or '')
        if pid not in checked_projects:
            design_access.ensure_row_project_write(db, auth, pid)
            checked_projects.add(pid)
    deleted: list[str] = []
    failed: list[dict[str, str]] = []
    seen_deleted: set[str] = set()
    for cid in ids:
        row = rows_by_id.get(cid)
        if row is None or cid in seen_deleted:
            failed.append({'id': cid, 'error': '逻辑用例不存在'})
            continue
        seen_deleted.add(cid)
        db.delete(row)
        deleted.append(cid)
    if deleted:
        db.commit()
    return {'success': len(failed) == 0, 'deleted_count': len(deleted), 'failed_count': len(failed), 'deleted': deleted, 'failed': failed}
