"""兼容重导出：真源已收敛至 ``autopilot_platform.ap.report.result_json``。"""

from __future__ import annotations

from autopilot_platform.ap.report.result_json import (
    _attachments_from_cases,
    _trace_fields_from_path,
    cases_from_suite,
    default_result_json_path,
    has_missing_verification,
    write_result_json,
)

__all__ = [
    "_attachments_from_cases",
    "_trace_fields_from_path",
    "cases_from_suite",
    "default_result_json_path",
    "has_missing_verification",
    "write_result_json",
]
