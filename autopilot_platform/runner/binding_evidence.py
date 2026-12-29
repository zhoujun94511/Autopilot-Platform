"""兼容重导出：从工程 Binding / 用例 YAML 推导 automation_status_evidence（收敛至 ``ap``）。"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from autopilot_platform.ap.mgmt.binding_coverage import (
    active_steps,
    binding_counts,
    binding_coverage,
    enrich_failed_row_with_binding,
    status_for_passed_case,
)
from autopilot_platform.ap.mgmt.case_trace import has_mapping_required
from autopilot_platform.ap.report.result_json import has_missing_verification


def _expected_results_from_source(source_path: str) -> tuple[str, ...]:
    path = (source_path or "").strip()
    if not path or not path.lower().endswith((".yaml", ".yml")):
        return ()
    try:
        import yaml
    except ImportError:
        return ()
    try:
        data = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    except (OSError, TypeError, ValueError, UnicodeError, yaml.YAMLError):
        return ()
    if not isinstance(data, dict):
        return ()
    raw = data.get("expected_results")
    if isinstance(raw, (list, tuple)):
        return tuple(str(x).strip() for x in raw if isinstance(x, str) and x.strip())
    return ()


def attach_status_evidence(
    item: dict[str, Any],
    *,
    source_path: str,
    project_dir: str,
    passed: bool,
) -> None:
    """就地写入 mapping_required / automation_status_evidence（对齐 ap.report.result_json）。"""
    logical_case_id = str(item.get("logical_case_id") or "").strip()
    if not source_path or not logical_case_id:
        return
    raw_steps = item.get("steps")
    step_rows: list[dict[str, Any]] = (
        [r for r in raw_steps if isinstance(r, dict)]
        if isinstance(raw_steps, list)
        else []
    )
    mapping_required = has_mapping_required(source_path) or any(
        row.get("fail_reason") == "manual_expectation"
        for row in step_rows
    )
    item["mapping_required"] = mapping_required
    if passed:
        evidence = status_for_passed_case(
            tc_path=source_path,
            logical_case_id=logical_case_id,
            project_dir=project_dir or None,
        )
        raw_expected = item.get("expected_results")
        expected_results: tuple[str, ...]
        if isinstance(raw_expected, (list, tuple)):
            expected_results = tuple(
                str(x).strip() for x in raw_expected if isinstance(x, str) and x.strip()
            )
        else:
            expected_results = _expected_results_from_source(source_path)
        if evidence in ("EXECUTABLE", "BINDING_PARTIAL") and has_missing_verification(
            step_rows, expected_results=expected_results
        ):
            evidence = "PENDING_VERIFY"
        item["automation_status_evidence"] = evidence
    else:
        item["automation_status_evidence"] = (
            "MAPPING_REQUIRED" if mapping_required else "DEBUGGING"
        )


__all__ = [
    "active_steps",
    "attach_status_evidence",
    "binding_counts",
    "binding_coverage",
    "enrich_failed_row_with_binding",
    "has_mapping_required",
    "status_for_passed_case",
]
