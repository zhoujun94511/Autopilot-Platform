"""任务失败报告 AI 归因与修复建议（确定性快分类 + 可选 LLM 增强）。"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
import json
import logging
import re
from typing import Any, Callable, Literal, Sequence

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..core.models import CaseRunRow, JobRow, ProjectRow, db_get
from ..services import reports as reports_svc
from ..services.execution.jobs.logs import read_job_log
from . import ai_client, ai_config, ai_usage

log = logging.getLogger("autopilot_platform.platform.ai.failure_triage")

FailureCategory = Literal[
    "product_bug",
    "locator_stale",
    "env_flaky",
    "data_issue",
    "script_error",
    "unknown",
]

CATEGORY_LABELS: dict[str, str] = {
    "product_bug": "疑似产品缺陷",
    "locator_stale": "元素定位失效",
    "env_flaky": "环境/设备波动",
    "data_issue": "测试数据或鉴权问题",
    "script_error": "脚本/参数错误",
    "unknown": "待人工排查",
}

VALID_CATEGORIES = frozenset(CATEGORY_LABELS.keys())

_CATEGORY_ORDER: tuple[str, ...] = (
    "locator_stale",
    "product_bug",
    "script_error",
    "data_issue",
    "env_flaky",
)

_CATEGORY_PATTERNS: dict[str, tuple[tuple[str, re.Pattern[str]], ...]] = {
    "locator_stale": (
        ("NoSuchElement", re.compile(r"NoSuchElement(?:Exception)?", re.IGNORECASE)),
        ("LocatorLookupError", re.compile(r"LocatorLookupError", re.IGNORECASE)),
        ("元素未找到", re.compile(r"元素未找到|找不到元素|元素定位失败")),
        (
            "timeout waiting for selector",
            re.compile(r"timeout\s+waiting\s+for\s+(?:selector|locator|element)", re.IGNORECASE),
        ),
        ("stale element", re.compile(r"stale\s+element|StaleElementReference", re.IGNORECASE)),
        ("unable to locate", re.compile(r"unable\s+to\s+locate\s+element", re.IGNORECASE)),
        (
            "element not interactable",
            re.compile(r"ElementNotInteractable|ElementClickIntercepted", re.IGNORECASE),
        ),
    ),
    "env_flaky": (
        ("device offline", re.compile(r"device[_\s-]?offline|设备离线|设备未连接|no\s+devices/emulators", re.IGNORECASE)),
        ("Appium/WDA error", re.compile(r"\b(?:appium|webdriveragent|wda)\b", re.IGNORECASE)),
        ("tunnel error", re.compile(r"\btunnel\b.*(?:error|fail|closed|reset|timeout)|tunnel\s+disconnected", re.IGNORECASE)),
        (
            "HTTP 502/503/504",
            re.compile(
                r"\b(?:HTTP|status(?:_code)?|code)\s*[:=]?\s*(?:502|503|504)\b|Bad\s+Gateway|Service\s+Unavailable",
                re.IGNORECASE,
            ),
        ),
        (
            "connection refused/reset",
            re.compile(
                r"connection\s+(?:refused|reset|aborted)|ECONNREFUSED|ECONNRESET|ETIMEDOUT|ConnectTimeout|ReadTimeout",
                re.IGNORECASE,
            ),
        ),
        ("network error", re.compile(r"network\s+(?:is\s+)?unreachable|socket\s+hang\s+up|adb\s+.*(?:error|failed|offline)", re.IGNORECASE)),
    ),
    "product_bug": (
        ("AssertionError", re.compile(r"AssertionError|assertion\s+failed|断言失败", re.IGNORECASE)),
        ("expected mismatch", re.compile(r"预期|期望|\bexpected\b.*(?:actual|got|but|!=)|actual\s*!=", re.IGNORECASE)),
        ("status mismatch", re.compile(r"status(?:_code)?\s*!=\s*\d+", re.IGNORECASE)),
        ("verify/assert keyword", re.compile(r"\b(?:verify_|http_assert_|assert_)\w+", re.IGNORECASE)),
        ("HTTP 500", re.compile(r"\bHTTP\s*500\b|Internal\s+Server\s+Error", re.IGNORECASE)),
    ),
    "data_issue": (
        ("missing test data", re.compile(r"missing\s+(?:test\s+)?data|测试数据缺失|缺少测试数据", re.IGNORECASE)),
        ("file not found", re.compile(r"FileNotFoundError|file\s+not\s+found|No\s+such\s+file|文件不存在", re.IGNORECASE)),
        (
            "unresolved variable",
            re.compile(r"variable\s+unresolved|unresolved\s+variable|变量未解析|未定义变量|\$\{[A-Za-z0-9_.-]+\}", re.IGNORECASE),
        ),
        (
            "HTTP 401/403 auth",
            re.compile(
                r"\b(?:HTTP|status(?:_code)?|code)\s*[:=]?\s*(?:401|403)\b|\bUnauthorized\b|\bForbidden\b|鉴权失败|权限不足|token\s+expired",
                re.IGNORECASE,
            ),
        ),
    ),
    "script_error": (
        ("unknown keyword", re.compile(r"unknown\s+keyword|未知关键字|KeywordNotFound", re.IGNORECASE)),
        ("syntax error", re.compile(r"SyntaxError|IndentationError|yaml\.scanner|JSONDecodeError", re.IGNORECASE)),
        ("TypeError/ValueError", re.compile(r"\b(?:TypeError|ValueError|KeyError|AttributeError|NameError)\b")),
        (
            "invalid params",
            re.compile(r"invalid\s+param|参数错误|缺少必填参数|missing\s+\d+\s+required|unexpected\s+keyword\s+argument", re.IGNORECASE),
        ),
    ),
}

_DEFAULT_SUMMARY_AND_FIX: dict[str, tuple[str, str, str]] = {
    "locator_stale": (
        "执行因页面/控件定位失效中断。",
        "目标元素未找到、定位超时或 DOM/视图树已刷新导致旧引用失效。",
        "检查被测页面是否改版或存在异步加载延迟；优先改用稳定的 resource-id / accessibility_id / data-testid，并在点击前增加显式等待。",
    ),
    "env_flaky": (
        "执行受设备、网络或底层驱动波动影响而失败。",
        "设备离线、Appium/WDA 会话断开、隧道异常或上游服务返回 502/503/连接拒绝。",
        "检查 Runner 与测试机连接状态、重启 Appium/WDA 或隧道服务，确认环境健康后重试该任务。",
    ),
    "product_bug": (
        "执行触发业务断言失败，疑似产品缺陷。",
        "接口返回码或页面实际展示结果与用例预期不一致。",
        "结合失败步骤的截图、响应体与后端日志复现问题，确认非预期变更后提单跟进修复。",
    ),
    "data_issue": (
        "执行因测试数据缺失、变量未解析或鉴权受限失败。",
        "依赖的测试文件/数据未就绪、环境变量未配置或账号令牌返回 401/403。",
        "核对任务绑定的环境凭据、测试数据文件与变量占位符，补齐数据或刷新有效 Token 后重试。",
    ),
    "script_error": (
        "用例脚本语法、关键字名称或参数类型存在错误。",
        "脚本引用了未注册关键字或传入了不符合参数契约的类型/取值。",
        "根据报错堆栈修正关键字 ID 与参数结构，在本地或设计器校验通过后再重新提交执行。",
    ),
    "unknown": (
        "任务执行失败，暂未命中明确的自动化归因规则。",
        "日志与报错信息不足以唯一判定具体根因。",
        "请查看完整执行日志、失败截图与 result.json 详情进行人工排查。",
    ),
}

_TRIAGE_SYSTEM_PROMPT = """你是资深自动化测试失败归因专家。
请根据任务元信息、失败步骤、日志片段以及初步规则归因，输出结构化 JSON。

硬性要求：
1. 只输出合法 JSON 对象，不要 Markdown 代码围栏，不要额外解释。
2. category 必须是以下 6 个枚举之一：
   product_bug | locator_stale | env_flaky | data_issue | script_error | unknown
3. confidence 为 0 到 1 之间的浮点数。
4. summary、root_cause、suggested_fix 使用简洁、可落地的简体中文。
5. evidence 为不超过 6 条的简短关键证据字符串列表。

JSON 结构：
{
  "category": "locator_stale",
  "confidence": 0.88,
  "summary": "一句话概括失败现象",
  "root_cause": "具体根因分析",
  "suggested_fix": "明确可执行的修复建议",
  "evidence": ["证据1", "证据2"]
}
"""


@dataclass
class FailureTriageResult:
    job_id: str
    category: str
    category_label: str
    confidence: float
    summary: str
    root_cause: str
    suggested_fix: str
    affected_steps: list[dict[str, str]] = field(default_factory=list)
    used_llm: bool = False
    evidence: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _normalize_step(raw: dict[str, Any]) -> dict[str, str]:
    return {
        "case_name": str(raw.get("case_name") or "").strip(),
        "step_name": str(raw.get("step_name") or "").strip(),
        "keyword_id": str(raw.get("keyword_id") or "").strip(),
        "error": str(raw.get("error") or raw.get("error_message") or "").strip()[:500],
    }


def _extract_error_lines(log_tail: str, *, limit: int = 4) -> list[str]:
    if not log_tail:
        return []
    hits: list[str] = []
    pat = re.compile(
        r"(?:error|exception|failed|traceback|assert|timeout|refused|offline|401|403|502|503|元素未找到|断言失败)",
        re.IGNORECASE,
    )
    for line in reversed(log_tail.splitlines()):
        cleaned = line.strip()
        if not cleaned:
            continue
        if pat.search(cleaned):
            hits.append(cleaned[:240])
            if len(hits) >= limit:
                break
    hits.reverse()
    return hits


def classify_failure_deterministic(
    failed_steps: Sequence[dict[str, Any]] | None,
    log_tail: str = "",
    job_error: str = "",
) -> dict[str, Any]:
    """基于高信噪比规则快速预分类任务失败。"""
    norm_steps = [_normalize_step(s) for s in (failed_steps or []) if isinstance(s, dict)]

    primary_parts: list[str] = []
    if job_error and job_error.strip():
        primary_parts.append(job_error.strip())
    for step in norm_steps:
        for key in ("keyword_id", "error", "step_name"):
            val = step.get(key)
            if val:
                primary_parts.append(val)
    primary_text = "\n".join(primary_parts)
    secondary_text = (log_tail or "")[-12000:]

    scores: dict[str, int] = {cat: 0 for cat in _CATEGORY_ORDER}
    matched_labels: dict[str, list[str]] = {cat: [] for cat in _CATEGORY_ORDER}

    for cat in _CATEGORY_ORDER:
        for label, pattern in _CATEGORY_PATTERNS[cat]:
            hit_primary = bool(primary_text and pattern.search(primary_text))
            hit_secondary = bool(secondary_text and pattern.search(secondary_text))
            if hit_primary:
                scores[cat] += 3
                matched_labels[cat].append(label)
            elif hit_secondary:
                scores[cat] += 1
                matched_labels[cat].append(label)

    best_cat = "unknown"
    best_score = 0
    for cat in _CATEGORY_ORDER:
        if scores[cat] > best_score:
            best_score = scores[cat]
            best_cat = cat

    if best_score == 0:
        confidence = 0.2
    else:
        distinct_hits = len(matched_labels[best_cat])
        confidence = round(min(0.92, 0.62 + 0.08 * max(0, distinct_hits - 1) + (0.06 if best_score >= 3 else 0.0)), 2)

    default_summary, default_root, default_fix = _DEFAULT_SUMMARY_AND_FIX[best_cat]

    first_err = ""
    if norm_steps and norm_steps[0]["error"]:
        first_err = norm_steps[0]["error"]
    elif job_error and job_error.strip():
        first_err = job_error.strip()

    if first_err and best_cat != "unknown":
        snippet = first_err[:160]
        summary = f"{default_summary}（关键报错：{snippet}）"
    else:
        summary = default_summary

    evidence: list[str] = []
    if best_cat != "unknown" and matched_labels[best_cat]:
        evidence.append(f"命中规则({best_cat}): {', '.join(matched_labels[best_cat][:4])}")
    if job_error and job_error.strip():
        evidence.append(f"Job Error: {job_error.strip()[:240]}")
    for step in norm_steps[:3]:
        if step["error"]:
            prefix = " / ".join(p for p in (step["case_name"], step["step_name"], step["keyword_id"]) if p)
            evidence.append(f"{prefix}: {step['error'][:200]}" if prefix else step["error"][:200])
    for line in _extract_error_lines(secondary_text, limit=3):
        if line not in evidence:
            evidence.append(line)

    return {
        "category": best_cat,
        "category_label": CATEGORY_LABELS[best_cat],
        "confidence": confidence,
        "summary": summary,
        "root_cause": default_root,
        "suggested_fix": default_fix,
        "affected_steps": norm_steps,
        "used_llm": False,
        "evidence": evidence[:8],
    }


def _collect_failed_steps_from_result_json(db: Session, job_id: str) -> list[dict[str, str]]:
    try:
        result_path = reports_svc.resolve_job_result_json_path(db, job_id)
    except (LookupError, FileNotFoundError, OSError, ValueError):
        return []
    try:
        payload = json.loads(result_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return []
    if not isinstance(payload, dict):
        return []

    raw_cases = payload.get("cases")
    if not isinstance(raw_cases, list):
        return []

    failed_steps: list[dict[str, str]] = []
    pass_states = {"pass", "passed", "skip", "skipped", "ok", "succeeded"}

    for case in raw_cases:
        if not isinstance(case, dict):
            continue
        case_name = str(case.get("name") or case.get("case_name") or case.get("id") or "").strip()
        case_status = str(case.get("status") or "").strip().lower()
        raw_steps = case.get("steps")
        case_had_failed_step = False
        if isinstance(raw_steps, list):
            for step in raw_steps:
                if not isinstance(step, dict):
                    continue
                step_status = str(step.get("status") or "").strip().lower()
                step_err = str(
                    step.get("error") or step.get("error_message") or step.get("message") or ""
                ).strip()
                fail_reason = str(step.get("fail_reason") or "").strip()
                fail_class = str(step.get("fail_class") or "").strip()
                if fail_reason and fail_reason not in step_err:
                    step_err = f"{step_err}; {fail_reason}" if step_err else fail_reason
                if fail_class and fail_class not in step_err:
                    step_err = f"{fail_class}: {step_err}" if step_err else fail_class
                if step_status and step_status not in pass_states:
                    case_had_failed_step = True
                    resolved_kw = str(step.get("resolved_keyword_id") or "").strip()
                    raw_kw = str(
                        step.get("keyword_id") or step.get("keyword") or step.get("action") or ""
                    ).strip()
                    failed_steps.append(
                        _normalize_step(
                            {
                                "case_name": case_name,
                                "step_name": step.get("name") or step.get("step_name") or "",
                                "keyword_id": resolved_kw or raw_kw,
                                "error": step_err,
                            }
                        )
                    )
        if not case_had_failed_step and case_status and case_status not in pass_states:
            case_err = str(case.get("error_message") or case.get("error") or case.get("message") or "").strip()
            failed_steps.append(
                _normalize_step(
                    {
                        "case_name": case_name,
                        "step_name": "",
                        "keyword_id": str(case.get("keyword_id") or ""),
                        "error": case_err,
                    }
                )
            )
    return failed_steps


def _collect_failed_case_runs(db: Session, job_id: str) -> list[dict[str, str]]:
    rows = (
        db.execute(select(CaseRunRow).where(CaseRunRow.job_id == job_id))
        .scalars()
        .all()
    )
    pass_states = {"pass", "passed", "skip", "skipped"}
    out: list[dict[str, str]] = []
    for row in rows:
        st = str(row.status or "").strip().lower()
        if st in pass_states:
            continue
        err = str(row.error_message or "").strip()
        if row.fail_class and row.fail_class not in err:
            err = f"{row.fail_class}: {err}" if err else str(row.fail_class)
        out.append(
            _normalize_step(
                {
                    "case_name": row.case_name or row.case_id or "",
                    "step_name": "",
                    "keyword_id": "",
                    "error": err,
                }
            )
        )
    return out


def _merge_affected_steps(
    primary: list[dict[str, str]],
    secondary: list[dict[str, str]],
) -> list[dict[str, str]]:
    merged: list[dict[str, str]] = []
    seen: set[tuple[str, str, str, str]] = set()
    for item in (*primary, *secondary):
        key = (
            item.get("case_name", ""),
            item.get("step_name", ""),
            item.get("keyword_id", ""),
            item.get("error", ""),
        )
        if key in seen:
            continue
        seen.add(key)
        merged.append(item)
    return merged[:20]


def _parse_llm_json(raw_text: str) -> dict[str, Any]:
    cleaned = (raw_text or "").strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned, flags=re.IGNORECASE)
        cleaned = re.sub(r"\s*```$", "", cleaned).strip()
    try:
        parsed = json.loads(cleaned)
    except json.JSONDecodeError:
        start = cleaned.find("{")
        end = cleaned.rfind("}")
        if start == -1 or end == -1 or end <= start:
            raise
        parsed = json.loads(cleaned[start : end + 1])
    if not isinstance(parsed, dict):
        raise ValueError("LLM triage response must be a JSON object")
    return parsed


_REDACT_URL_CREDS_RE = re.compile(r"(https?://)([^:\s/@]+):([^@\s/]+)@")
_REDACT_AUTH_BASIC_RE = re.compile(r"(?i)Authorization\s*:\s*Basic\s+[^\s,;'\"]+")
_REDACT_BEARER_RE = re.compile(r"(?i)\bBearer\s+[^\s,;'\")\]]+")
_REDACT_INTRINSIC_KEY_RE = re.compile(
    r"\b(?:sk-[A-Za-z0-9_-]{8,}|ghp_[A-Za-z0-9]{8,}|github_pat_[A-Za-z0-9_]{8,}|AKIA[0-9A-Z]{16}|eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+)?)\b"
)
_REDACT_KV_SECRET_RE = re.compile(
    r"(?i)\b(password|passwd|pwd|secret|token|api[_-]?key|access[_-]?key)[\"']?\s*[:=]\s*[\"']?[^\s,;'\x22&]+[\"']?"
)


def _redact_sensitive_text(text: str) -> str:
    """脱敏日志与报错中的令牌、密钥、密码和 URL 凭据，防止外泄至外部 LLM。"""
    if not text:
        return ""
    out = _REDACT_URL_CREDS_RE.sub(r"\1\2:***@", text)
    out = _REDACT_AUTH_BASIC_RE.sub("Authorization: Basic ***", out)
    out = _REDACT_BEARER_RE.sub("Bearer ***", out)
    out = _REDACT_INTRINSIC_KEY_RE.sub("***", out)
    out = _REDACT_KV_SECRET_RE.sub(r"\1=***", out)
    return out


def _project_org_id(db: Session, project_id: str | None) -> str:
    pid = (project_id or "").strip()
    if not pid:
        return ""
    proj = db_get(db, ProjectRow, pid)
    return str(getattr(proj, "org_id", "") or "").strip() if proj is not None else ""


def _build_triage_messages(
    job: JobRow,
    det: dict[str, Any],
    log_tail: str,
) -> list[dict[str, Any]]:
    redacted_steps = [
        {
            **step,
            "error": _redact_sensitive_text(str(step.get("error") or "")),
        }
        for step in det["affected_steps"][:8]
    ]
    payload = {
        "job": {
            "id": job.id,
            "name": job.name,
            "platform": job.platform,
            "status": job.status,
            "error": _redact_sensitive_text(str(job.error or ""))[:800],
        },
        "pre_classification": {
            "category": det["category"],
            "confidence": det["confidence"],
            "summary": _redact_sensitive_text(str(det.get("summary") or "")),
        },
        "affected_steps": redacted_steps,
        "log_tail": _redact_sensitive_text((log_tail or "")[-4000:])[-3000:],
    }
    return [
        {"role": "system", "content": _TRIAGE_SYSTEM_PROMPT},
        {
            "role": "user",
            "content": "请对以下失败任务进行归因并给出修复建议：\n"
            + json.dumps(payload, ensure_ascii=False, indent=2),
        },
    ]


def triage_job_failure(
    db: Session,
    job_id: str,
    *,
    use_llm: bool = True,
    llm_fn: Callable[[list[dict[str, Any]]], str] | None = None,
) -> dict[str, Any]:
    """对任务失败报告进行归因分析（先确定性分类，可选 LLM 精炼，失败自动降级）。"""
    job = db_get(db, JobRow, job_id)
    if job is None:
        raise LookupError(f"任务不存在: {job_id}")

    try:
        log_tail, _ = read_job_log(job_id, tail=16384)
    except (FileNotFoundError, ValueError, OSError):
        log_tail = ""

    result_steps = _collect_failed_steps_from_result_json(db, job_id)
    case_run_steps = _collect_failed_case_runs(db, job_id)
    affected_steps = _merge_affected_steps(result_steps, case_run_steps)

    det = classify_failure_deterministic(
        affected_steps,
        log_tail=log_tail,
        job_error=str(job.error or ""),
    )

    category = str(det["category"])
    confidence = float(det["confidence"])
    summary = str(det["summary"])
    root_cause = str(det["root_cause"])
    suggested_fix = str(det["suggested_fix"])
    evidence = list(det["evidence"])
    used_llm = False

    job_id_val = str(job.id)
    should_call_llm = bool(use_llm and (llm_fn is not None or ai_config.ai_enabled()))
    if should_call_llm:
        messages = _build_triage_messages(job, det, log_tail)
        project_id_val = str(job.project_id or "")
        org_id_val = _project_org_id(db, job.project_id)
        # Release DB transaction/connection before slow LLM HTTP calls.
        db.commit()
        scope_token = ai_usage.set_ai_billing_scope(
            project_id=project_id_val,
            org_id=org_id_val,
        )
        try:
            if llm_fn is not None:
                raw_reply = llm_fn(messages)
            else:
                raw_reply = ai_client.chat_completions(
                    messages,
                    temperature=0.1,
                    max_tokens=800,
                    usage_source="failure_triage",
                )
            parsed = _parse_llm_json(str(raw_reply or ""))
            llm_cat = str(parsed.get("category") or "").strip().lower()
            if llm_cat in VALID_CATEGORIES:
                category = llm_cat
            raw_conf = parsed.get("confidence")
            if isinstance(raw_conf, (int, float)) and not isinstance(raw_conf, bool):
                confidence = round(max(0.0, min(1.0, float(raw_conf))), 2)
            llm_summary = str(parsed.get("summary") or "").strip()
            if llm_summary:
                summary = llm_summary
            llm_root = str(parsed.get("root_cause") or "").strip()
            if llm_root:
                root_cause = llm_root
            llm_fix = str(parsed.get("suggested_fix") or "").strip()
            if llm_fix:
                suggested_fix = llm_fix
            llm_ev = parsed.get("evidence")
            if isinstance(llm_ev, list):
                for item in llm_ev:
                    s = str(item or "").strip()
                    if s and s not in evidence:
                        evidence.append(s[:240])
            used_llm = True
        except Exception as exc:  # noqa: BLE001
            log.warning("LLM failure triage fallback for job %s: %s", job_id, exc)
            used_llm = False
        finally:
            ai_usage.reset_ai_billing_scope(scope_token)

    result = FailureTriageResult(
        job_id=job_id_val,
        category=category,
        category_label=CATEGORY_LABELS.get(category, CATEGORY_LABELS["unknown"]),
        confidence=confidence,
        summary=summary,
        root_cause=root_cause,
        suggested_fix=suggested_fix,
        affected_steps=affected_steps,
        used_llm=used_llm,
        evidence=evidence[:8],
    )
    return result.to_dict()


__all__ = [
    "CATEGORY_LABELS",
    "FailureCategory",
    "FailureTriageResult",
    "VALID_CATEGORIES",
    "classify_failure_deterministic",
    "triage_job_failure",
]
