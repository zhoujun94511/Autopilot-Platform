"""AI Prompt 版本注册表：内置版本化模板 + 环境变量 JSON 覆盖。"""

from __future__ import annotations

import hashlib
import json
import logging
import os
from dataclasses import dataclass

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class PromptTemplate:
    key: str
    version: str
    content: str
    sha256: str


def _make_template(key: str, version: str, content: str) -> PromptTemplate:
    digest = hashlib.sha256(content.encode("utf-8")).hexdigest()
    return PromptTemplate(key=key, version=version, content=content, sha256=digest)


_BUILTIN_PROMPTS: dict[str, dict[str, PromptTemplate]] = {
    "design_chat_system": {
        "1.0.0": _make_template(
            "design_chat_system",
            "1.0.0",
            (
                "你是 AutoPilot Platform 的资深测试设计助手。"
                "基于项目需求文档、业务规则与已确认知识库内容回答问题，"
                "优先给出结构化、可验收、无底层定位器耦合的测试设计建议。"
            ),
        ),
    },
    "case_generation_system": {
        "1.0.0": _make_template(
            "case_generation_system",
            "1.0.0",
            (
                "你是资深测试设计专家。根据需求生成意图测试用例，"
                "严禁输出 Appium/Selenium/xpath/css 等底层定位细节，"
                "确保 logical_steps、intent_steps 与 expected_results 完整可核验并严格输出 JSON。"
            ),
        ),
    },
    "requirement_analysis_system": {
        "1.0.0": _make_template(
            "requirement_analysis_system",
            "1.0.0",
            (
                "你是资深需求分析师。请从输入文档中提取结构化需求条目、测试点与业务规则，"
                "保持内容准确、可验收、不臆造原文未提及的约束，并严格输出 JSON。"
            ),
        ),
    },
}

_DEFAULT_VERSIONS: dict[str, str] = {
    "design_chat_system": "1.0.0",
    "case_generation_system": "1.0.0",
    "requirement_analysis_system": "1.0.0",
}


def _load_env_overrides() -> dict[str, dict[str, PromptTemplate]]:
    raw = (os.environ.get("AP_PROMPT_OVERRIDES_JSON") or "").strip()
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except (ValueError, TypeError) as exc:
        logger.warning("Invalid AP_PROMPT_OVERRIDES_JSON ignored: %s", exc)
        return {}
    if not isinstance(parsed, dict):
        logger.warning("AP_PROMPT_OVERRIDES_JSON must be a JSON object")
        return {}

    overrides: dict[str, dict[str, PromptTemplate]] = {}
    for key, val in parsed.items():
        if not isinstance(key, str) or not key.strip():
            continue
        k = key.strip()
        if isinstance(val, str):
            ver = "override"
            overrides[k] = {ver: _make_template(k, ver, val)}
        elif isinstance(val, dict):
            if "content" in val and isinstance(val["content"], str):
                ver = str(val.get("version") or "override").strip() or "override"
                overrides[k] = {ver: _make_template(k, ver, val["content"])}
            else:
                ver_map: dict[str, PromptTemplate] = {}
                for ver_key, ver_val in val.items():
                    if isinstance(ver_key, str) and isinstance(ver_val, str):
                        v = ver_key.strip()
                        if v:
                            ver_map[v] = _make_template(k, v, ver_val)
                if ver_map:
                    overrides[k] = ver_map
    return overrides


def get_prompt(key: str, *, version: str | None = None) -> PromptTemplate:
    """按 key（及可选 version）获取 PromptTemplate，支持 ``AP_PROMPT_OVERRIDES_JSON`` 覆盖。"""
    k = (key or "").strip()
    if not k:
        raise KeyError("Prompt key must not be empty")

    overrides = _load_env_overrides()
    override_versions = overrides.get(k)
    builtin_versions = _BUILTIN_PROMPTS.get(k)

    if version is not None:
        v = version.strip()
        if override_versions and v in override_versions:
            return override_versions[v]
        if builtin_versions and v in builtin_versions:
            return builtin_versions[v]
        raise KeyError(f"Prompt {k!r} with version {v!r} not found")

    if override_versions:
        # 存在环境覆盖时优先返回覆盖版本（取最后一个注册版本作为最新覆盖）
        latest_ver = list(override_versions.keys())[-1]
        return override_versions[latest_ver]

    if builtin_versions:
        default_ver = _DEFAULT_VERSIONS.get(k) or list(builtin_versions.keys())[-1]
        return builtin_versions[default_ver]

    raise KeyError(f"Unknown prompt key: {k!r}")


def list_prompts() -> list[dict[str, str]]:
    """列出当前生效的所有 Prompt 模板元数据（含内置与环境变量覆盖）。"""
    overrides = _load_env_overrides()
    all_keys = sorted(set(_BUILTIN_PROMPTS.keys()) | set(overrides.keys()))
    result: list[dict[str, str]] = []
    for key in all_keys:
        tpl = get_prompt(key)
        source = "override" if key in overrides else "builtin"
        result.append(
            {
                "key": tpl.key,
                "version": tpl.version,
                "sha256": tpl.sha256,
                "source": source,
            }
        )
    return result
