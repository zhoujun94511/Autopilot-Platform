"""报告存储、查询、证据与对比。"""

from .compare import compare_reports
from .evidence import list_job_evidence_files, resolve_job_evidence_file
from .junit_export import export_job_junit_xml
from .query import list_reports
from .storage import (
    ReportStorageError,
    purge_job_reports,
    resolve_job_report_path,
    resolve_job_result_json_path,
    store_job_report,
)

__all__ = [
    "ReportStorageError",
    "compare_reports",
    "export_job_junit_xml",
    "list_job_evidence_files",
    "list_reports",
    "purge_job_reports",
    "resolve_job_evidence_file",
    "resolve_job_report_path",
    "resolve_job_result_json_path",
    "store_job_report",
]
