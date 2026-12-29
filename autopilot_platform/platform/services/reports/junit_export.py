"""JUnit XML 报告导出（CI/CD 集成：Jenkins / GitLab CI / GitHub Actions）。"""

from __future__ import annotations

import json
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

from sqlalchemy.orm import Session

from ...core import api_messages as msg
from ...core.models import JobRow, ReportRow, db_get
from .storage import resolve_job_result_json_path


def _ms_to_sec_str(value: Any) -> str:
    try:
        ms = float(value or 0)
    except (TypeError, ValueError):
        ms = 0.0
    if ms < 0:
        ms = 0.0
    return f"{ms / 1000.0:.3f}"


def _normalize_status(raw: Any) -> str:
    text = str(raw or "").strip().lower()
    if text in ("passed", "pass", "ok", "success", "succeeded"):
        return "passed"
    if text in ("skipped", "skip"):
        return "skipped"
    if text in ("error", "errored"):
        return "error"
    return "failed"


def _add_case_properties(tc: ET.Element, case: dict[str, Any]) -> None:
    props: list[tuple[str, str]] = []
    if "flaky" in case and case.get("flaky") is not None:
        props.append(("flaky", "true" if bool(case.get("flaky")) else "false"))
    fail_class = str(case.get("fail_class") or "").strip()
    if fail_class:
        props.append(("fail_class", fail_class))
    case_key = str(case.get("case_key") or "").strip()
    if case_key:
        props.append(("case_key", case_key))
    if not props:
        return
    props_el = ET.SubElement(tc, "properties")
    for name, val in props:
        ET.SubElement(props_el, "property", {"name": name, "value": val})


def build_junit_xml_from_result(
    payload: dict[str, Any],
    *,
    suite_name: str = "autopilot",
) -> bytes:
    """将 ``result.json`` 字典转换为 UTF-8 标准 JUnit XML 字节流。"""
    raw_suite = payload.get("suite")
    suite_meta: dict[str, Any] = raw_suite if isinstance(raw_suite, dict) else {}
    raw_cases = payload.get("cases")
    cases = [c for c in raw_cases if isinstance(c, dict)] if isinstance(raw_cases, list) else []

    name = (suite_name or str(suite_meta.get("name") or "") or "autopilot").strip()
    root = ET.Element("testsuites", {"name": name})

    if cases:
        tests = len(cases)
        failures = 0
        errors = 0
        skipped = 0
        total_ms = 0.0
        suite_el = ET.SubElement(root, "testsuite", {"name": name})

        for idx, case in enumerate(cases, start=1):
            case_name = (
                str(
                    case.get("name")
                    or case.get("case_key")
                    or case.get("logical_case_id")
                    or f"case-{idx}"
                ).strip()
                or f"case-{idx}"
            )
            classname = (
                str(
                    case.get("classname")
                    or case.get("suite")
                    or case.get("relative_path")
                    or name
                ).strip()
                or name
            )
            dur_ms = case.get("duration_ms")
            try:
                total_ms += max(0.0, float(dur_ms or 0))
            except (TypeError, ValueError):
                pass

            tc = ET.SubElement(
                suite_el,
                "testcase",
                {
                    "classname": classname,
                    "name": case_name,
                    "time": _ms_to_sec_str(dur_ms),
                },
            )
            _add_case_properties(tc, case)

            status = _normalize_status(case.get("status"))
            if status == "skipped":
                skipped += 1
                sk_msg = str(case.get("skip_reason") or case.get("message") or "").strip()
                sk_attrs = {"message": sk_msg} if sk_msg else {}
                ET.SubElement(tc, "skipped", sk_attrs)
            elif status == "error":
                errors += 1
                err_msg = str(
                    case.get("error_message") or case.get("message") or "Test error"
                ).strip()
                err_type = str(case.get("fail_class") or "Error").strip()
                err_el = ET.SubElement(
                    tc, "error", {"message": err_msg[:500], "type": err_type}
                )
                detail = str(case.get("traceback") or case.get("detail") or err_msg)
                if detail:
                    err_el.text = detail
            elif status == "failed":
                failures += 1
                fail_msg = str(
                    case.get("error_message") or case.get("message") or "Test failed"
                ).strip()
                fail_type = str(case.get("fail_class") or "AssertionError").strip()
                fail_el = ET.SubElement(
                    tc, "failure", {"message": fail_msg[:500], "type": fail_type}
                )
                detail = str(case.get("traceback") or case.get("detail") or fail_msg)
                if detail:
                    fail_el.text = detail

        suite_ms = suite_meta.get("duration_ms")
        time_str = _ms_to_sec_str(suite_ms if suite_ms else total_ms)
        attrs = {
            "tests": str(tests),
            "failures": str(failures),
            "errors": str(errors),
            "skipped": str(skipped),
            "time": time_str,
        }
        suite_el.attrib.update(attrs)
        root.attrib.update(attrs)
        return ET.tostring(root, encoding="utf-8", xml_declaration=True)

    # 无 cases[] 明细时，用 suite 汇总字段回退生成
    return _build_summary_junit_xml(
        suite_name=name,
        passed=int(suite_meta.get("passed") or 0),
        failed=int(suite_meta.get("failed") or 0),
        total=int(suite_meta.get("total") or 0),
        duration_ms=int(suite_meta.get("duration_ms") or 0),
        summary=str(suite_meta.get("summary") or ""),
    )


def _build_summary_junit_xml(
    *,
    suite_name: str,
    passed: int,
    failed: int,
    total: int,
    duration_ms: int,
    summary: str,
) -> bytes:
    name = (suite_name or "autopilot").strip()
    p_cnt = max(0, int(passed))
    f_cnt = max(0, int(failed))
    t_cnt = max(int(total), p_cnt + f_cnt)
    s_cnt = max(0, t_cnt - p_cnt - f_cnt)
    time_str = _ms_to_sec_str(duration_ms)

    attrs = {
        "name": name,
        "tests": str(t_cnt),
        "failures": str(f_cnt),
        "errors": "0",
        "skipped": str(s_cnt),
        "time": time_str,
    }
    root = ET.Element("testsuites", attrs)
    suite_el = ET.SubElement(root, "testsuite", attrs)

    for idx in range(1, p_cnt + 1):
        ET.SubElement(
            suite_el,
            "testcase",
            {"classname": name, "name": f"passed-{idx}", "time": "0.000"},
        )
    for idx in range(1, f_cnt + 1):
        tc = ET.SubElement(
            suite_el,
            "testcase",
            {"classname": name, "name": f"failed-{idx}", "time": "0.000"},
        )
        fail_el = ET.SubElement(
            tc,
            "failure",
            {"message": (summary or "Test failed")[:500], "type": "Failure"},
        )
        if summary:
            fail_el.text = summary
    for idx in range(1, s_cnt + 1):
        tc = ET.SubElement(
            suite_el,
            "testcase",
            {"classname": name, "name": f"skipped-{idx}", "time": "0.000"},
        )
        ET.SubElement(tc, "skipped")

    return ET.tostring(root, encoding="utf-8", xml_declaration=True)


def build_junit_xml_from_report_row(
    report: ReportRow,
    *,
    suite_name: str = "autopilot",
) -> bytes:
    """无 result.json 时从 ``ReportRow`` 汇总指标生成 JUnit XML。"""
    return _build_summary_junit_xml(
        suite_name=suite_name,
        passed=int(report.passed or 0),
        failed=int(report.failed or 0),
        total=int(report.total or 0),
        duration_ms=int(report.duration_ms or 0),
        summary=str(report.summary or ""),
    )


def export_job_junit_xml(db: Session, job_id: str) -> bytes:
    """导出指定任务的 JUnit XML（优先 ``result.json``，回退 ``ReportRow`` 汇总）。"""
    job = db_get(db, JobRow, job_id)
    if job is None:
        raise LookupError(msg.JOB_NOT_FOUND)
    rep = job.report
    if rep is None or rep.pending_delete_at is not None:
        raise LookupError(msg.REPORT_NOT_FOUND)

    suite_name = (job.name or job.id or "autopilot").strip()
    try:
        res_path = resolve_job_result_json_path(db, job_id)
        payload = json.loads(Path(res_path).read_text(encoding="utf-8"))
        if isinstance(payload, dict):
            return build_junit_xml_from_result(payload, suite_name=suite_name)
    except (LookupError, FileNotFoundError, OSError, UnicodeError, json.JSONDecodeError, ValueError):
        pass

    return build_junit_xml_from_report_row(rep, suite_name=suite_name)
