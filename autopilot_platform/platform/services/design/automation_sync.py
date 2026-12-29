"""批跑 result.json → 设计域 automation_status 回写。

当 cases[] 含 logical_case_id 时，按 IDE 写入的状态证据更新设计态：
- passed → EXECUTABLE / BINDING_PARTIAL / PENDING_VERIFY（缺验证时）
- failed → DEBUGGING / MAPPING_REQUIRED
其余状态不降级、不覆盖 PUBLISHED/DEPRECATED。
"""
from __future__ import annotations
import logging
from datetime import datetime, timezone
from typing import Any
from autopilot_platform.ap.report.result_json import has_missing_verification
from sqlalchemy import update
from sqlalchemy.orm import Session
from autopilot_platform.platform.design.design_models import LogicalCaseRow
from autopilot_platform.platform.core.models import db_get
log = logging.getLogger(__name__)
_PASS_TARGETS = frozenset({'PENDING_VERIFY', 'INTENT_READY', 'DEBUGGING', 'BINDING_PARTIAL', 'MAPPING_REQUIRED', 'LOGICAL_ONLY', 'EXECUTABLE'})
_FAIL_TARGETS = frozenset({'PENDING_VERIFY', 'INTENT_READY', 'EXECUTABLE', 'BINDING_PARTIAL', 'MAPPING_REQUIRED', 'LOGICAL_ONLY'})

def _norm_status(raw: Any) -> str:
    return str(raw or '').strip().lower()

def _case_passed(item: dict[str, Any]) -> bool | None:
    st = _norm_status(item.get('status'))
    if st in ('passed', 'pass', 'ok', 'success', 'succeeded'):
        return True
    if st in ('failed', 'fail', 'error', 'broken'):
        return False
    return None

def _target_status(item: dict[str, Any], passed: bool, expected_results=()) -> str:
    """消费 IDE run_status_sync 写入 result.json 的决策证据。"""
    evidence = str(item.get('automation_status_evidence') or '').strip().upper()
    if passed:
        reported_steps = item.get('steps')
        if evidence == 'PENDING_VERIFY' or has_missing_verification(
            reported_steps if isinstance(reported_steps, list) else [], expected_results
        ):
            return 'PENDING_VERIFY'
        if evidence in ('EXECUTABLE', 'BINDING_PARTIAL'):
            return evidence
        steps = item.get('steps')
        intents = [step for step in (steps if isinstance(steps, list) else []) if isinstance(step, dict) and str(step.get('intent_id') or '').strip()]
        complete_hits = {'cache', 'resolved', 'healed', 'rolled_back'}
        if intents and any((str(step.get('binding_hit') or '').strip().lower() not in complete_hits for step in intents)):
            return 'BINDING_PARTIAL'
        return 'EXECUTABLE'
    if evidence == 'MAPPING_REQUIRED' or bool(item.get('mapping_required')):
        return 'MAPPING_REQUIRED'
    return 'DEBUGGING'

_STATUS_PRECEDENCE: dict[str, int] = {
    'DEBUGGING': 0,
    'MAPPING_REQUIRED': 1,
    'PENDING_VERIFY': 2,
    'BINDING_PARTIAL': 3,
    'EXECUTABLE': 4,
}


def _aggregate_group_outcome(
    group: list[dict[str, Any]],
    required_expectations: Any = (),
) -> tuple[bool | None, str]:
    """聚合同一 (logical_case_id, revision_id) 在多设备/重复条目下的最坏状态。

    单条目保持原语义；多条目（如 parallel_device）任一失败或未知/未完成状态均降级为 DEBUGGING，
    防止单台通过设备将另一台失败设备覆盖为 EXECUTABLE。
    """
    if len(group) == 1:
        only = group[0]
        passed = _case_passed(only)
        if passed is None:
            return None, ''
        return passed, _target_status(only, passed, required_expectations)

    passed_flags = [_case_passed(it) for it in group]
    if all(p is None for p in passed_flags):
        return None, ''

    agg_passed = True
    worst_target = 'EXECUTABLE'
    worst_rank = _STATUS_PRECEDENCE[worst_target]
    for it, p in zip(group, passed_flags):
        if p is None or p is False:
            agg_passed = False
            cand = 'DEBUGGING' if p is None else _target_status(it, False, required_expectations)
            # 多设备并跑下若混合通过与失败（或任何非 MAPPING_REQUIRED 失败），强制 DEBUGGING
            if p is False and any(fp is True for fp in passed_flags):
                cand = 'DEBUGGING'
        else:
            cand = _target_status(it, True, required_expectations)
        rank = _STATUS_PRECEDENCE.get(cand, 0)
        if rank < worst_rank:
            worst_rank = rank
            worst_target = cand
    return agg_passed, worst_target


def apply_result_json_to_logical_cases(db: Session, payload: dict[str, Any], *, project_id: str | None=None,
                                      pinned_revisions: dict[str, str] | None=None) -> dict[str, Any]:
    """根据 result.json 回写 logical_case.automation_status。返回汇总。

    ``project_id`` 为 Job 所属项目时强制对齐：用例跨项目一律跳过，防止 scoped Runner
    借 result.json 篡改他项状态。
    """
    cases = payload.get('cases') if isinstance(payload, dict) else None
    if not isinstance(cases, list) or not cases:
        return {'updated': 0, 'skipped': 0, 'missing': 0, 'details': []}
    updated = 0
    skipped = 0
    missing = 0
    details: list[dict[str, str]] = []
    now = datetime.now(timezone.utc)
    job_project = (project_id or '').strip()

    grouped: dict[tuple[str, str], list[dict[str, Any]]] = {}
    group_order: list[tuple[str, str]] = []
    for item in cases:
        if not isinstance(item, dict):
            skipped += 1
            continue
        lc_id = str(item.get('logical_case_id') or '').strip()
        if not lc_id:
            skipped += 1
            continue
        rev_raw = str(item.get('revision_id') or '').strip()
        pinned_for_key = (pinned_revisions.get(lc_id) or '').strip() if pinned_revisions is not None else ''
        eff_rev = rev_raw or pinned_for_key
        key = (lc_id, eff_rev)
        if key not in grouped:
            grouped[key] = []
            group_order.append(key)
        grouped[key].append(item)

    # 若同一 logical_case_id 存在多个 revision 分组，先跳过版本不匹配分组，匹配的合并做最坏优先
    valid_by_case: dict[str, list[dict[str, Any]]] = {}
    valid_case_order: list[str] = []
    row_cache: dict[str, LogicalCaseRow] = {}

    for lc_id, _eff_rev in group_order:
        group_items = grouped[(lc_id, _eff_rev)]
        sample = group_items[0]
        # 单分组且全部未知状态时保持原有前置校验顺序（无需先查库）
        if all(_case_passed(it) is None for it in group_items) and lc_id not in valid_by_case:
            other_has_known = any(
                k_lc == lc_id and any(_case_passed(x) is not None for x in grouped[(k_lc, k_rev)])
                for k_lc, k_rev in group_order
                if (k_lc, k_rev) != (lc_id, _eff_rev)
            )
            if not other_has_known:
                skipped += len(group_items)
                for _ in group_items:
                    details.append({'logical_case_id': lc_id, 'action': 'skip_unknown_status'})
                continue

        row = row_cache.get(lc_id)
        if row is None and lc_id not in row_cache:
            found = db_get(db, LogicalCaseRow, lc_id)
            if found is None:
                missing += len(group_items)
                for _ in group_items:
                    details.append({'logical_case_id': lc_id, 'action': 'missing'})
                continue
            row = found
            row_cache[lc_id] = row
        if row is None:
            continue

        row_project = str(row.project_id or '').strip()
        if job_project and row_project and (row_project != job_project):
            skipped += len(group_items)
            for _ in group_items:
                details.append({'logical_case_id': lc_id, 'action': 'skip_project_mismatch', 'case_project': row_project, 'job_project': job_project})
            log.warning('skip automation_status sync: case %s project=%s != job project=%s', lc_id, row_project, job_project)
            continue

        pinned = pinned_revisions.get(lc_id) if pinned_revisions is not None else None
        matched_items: list[dict[str, Any]] = []
        for it in group_items:
            revision = str(it.get('revision_id') or '').strip()
            if (pinned_revisions is not None and pinned != row.revision_id
                    or revision and revision != row.revision_id
                    or not revision and row.requires_versioned_evidence and not pinned):
                skipped += 1
                details.append({'logical_case_id': lc_id, 'action': 'skip_revision_mismatch'})
                continue
            matched_items.append(it)
        if not matched_items:
            continue
        _ = sample
        if lc_id not in valid_by_case:
            valid_by_case[lc_id] = []
            valid_case_order.append(lc_id)
        valid_by_case[lc_id].extend(matched_items)

    for lc_id in valid_case_order:
        group_items = valid_by_case[lc_id]
        row = row_cache[lc_id]
        cur = str(row.automation_status or '').strip()
        if cur in ('PUBLISHED', 'DEPRECATED'):
            skipped += len(group_items)
            details.append({'logical_case_id': lc_id, 'action': 'skip_terminal', 'from': cur})
            continue
        pinned = pinned_revisions.get(lc_id) if pinned_revisions is not None else None
        any_rev = any(bool(str(it.get('revision_id') or '').strip()) for it in group_items)
        required = row.expected_results if (row.requires_versioned_evidence or any_rev or pinned) else ()
        passed, target = _aggregate_group_outcome(group_items, required)
        if passed is None:
            skipped += len(group_items)
            details.append({'logical_case_id': lc_id, 'action': 'skip_unknown_status'})
            continue
        if passed:
            if cur not in _PASS_TARGETS:
                skipped += 1
                details.append({'logical_case_id': lc_id, 'action': 'skip_pass', 'from': cur})
                continue
            if cur == target:
                skipped += 1
                continue
            if cur == 'EXECUTABLE' and target not in ('EXECUTABLE', 'PENDING_VERIFY', 'BINDING_PARTIAL'):
                skipped += 1
                details.append({'logical_case_id': lc_id, 'action': 'skip_pass', 'from': cur})
                continue
        else:
            if cur not in _FAIL_TARGETS and cur != 'DEBUGGING':
                skipped += 1
                details.append({'logical_case_id': lc_id, 'action': 'skip_fail', 'from': cur})
                continue
            if cur == target:
                skipped += 1
                continue
        # A design edit may have committed since this report was read.
        written = db.execute(update(LogicalCaseRow).where(
            LogicalCaseRow.id == lc_id,
            LogicalCaseRow.revision_id == row.revision_id,
            LogicalCaseRow.automation_status == cur,
        ).values(automation_status=target, updated_at=now))
        if not written.rowcount:
            skipped += 1
            continue
        updated += 1
        details.append({'logical_case_id': lc_id, 'action': 'set', 'from': cur, 'to': target})
    return {'updated': updated, 'skipped': skipped, 'missing': missing, 'details': details}
