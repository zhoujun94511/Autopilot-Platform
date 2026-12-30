"""LLM 结构化输出与原生 Tool Calling 辅助（无 GUI / 纯无头 Python）。

提供 OpenAI（``response_format: json_schema`` / ``tools``）与 Anthropic（``tools`` +
强制 ``tool_choice``）请求体构造、统一结构化响应抽取，以及不支持结构化输出网关的错误判定。
"""

from __future__ import annotations

import json
import re
from typing import Any

_UNSUPPORTED_MARKERS = (
    "response_format",
    "json_schema",
    "structured_output",
    "structured output",
    "tool_choice",
    "tools is not supported",
    "tools are not supported",
    "does not support tools",
    "does not support function",
    "unsupported parameter",
    "unknown field",
    "unrecognized request argument",
)


def _normalize_openai_tool(tool: dict[str, Any]) -> dict[str, Any]:
    if str(tool.get("type") or "").strip().lower() == "function" and isinstance(
        tool.get("function"), dict
    ):
        fn = dict(tool["function"])
        return {"type": "function", "function": fn}
    fn_obj: dict[str, Any] = {
        "name": str(tool.get("name") or "").strip(),
        "description": str(tool.get("description") or "").strip(),
        "parameters": dict(tool.get("parameters") or {"type": "object", "properties": {}}),
    }
    if "strict" in tool:
        fn_obj["strict"] = bool(tool["strict"])
    return {"type": "function", "function": fn_obj}


def build_openai_tool_payload(
    tools: list[dict[str, Any]],
    *,
    tool_choice: str | dict[str, Any] = "auto",
) -> dict[str, Any]:
    """构造 OpenAI Chat Completions 的 ``tools`` + ``tool_choice`` 请求片段。"""
    normalized = [_normalize_openai_tool(t) for t in (tools or []) if isinstance(t, dict)]
    return {
        "tools": normalized,
        "tool_choice": tool_choice,
    }


def build_openai_json_schema_format(
    name: str,
    schema: dict[str, Any],
    *,
    strict: bool = True,
) -> dict[str, Any]:
    """构造 OpenAI Structured Outputs ``response_format`` 字段。"""
    return {
        "type": "json_schema",
        "json_schema": {
            "name": str(name or "structured_output").strip() or "structured_output",
            "strict": bool(strict),
            "schema": dict(schema or {}),
        },
    }


def build_anthropic_tool_payload(
    tools: list[dict[str, Any]],
    *,
    forced_tool: str = "",
) -> dict[str, Any]:
    """将 OpenAI 风格 tool schema 转换为 Anthropic Messages API ``tools`` + ``tool_choice``。"""
    anthropic_tools: list[dict[str, Any]] = []
    for raw in tools or []:
        if not isinstance(raw, dict):
            continue
        if isinstance(raw.get("function"), dict):
            fn = raw["function"]
            name = str(fn.get("name") or "").strip()
            desc = str(fn.get("description") or "").strip()
            params = fn.get("parameters")
        else:
            name = str(raw.get("name") or "").strip()
            desc = str(raw.get("description") or "").strip()
            params = raw.get("input_schema") if raw.get("input_schema") is not None else raw.get("parameters")
        if not name:
            continue
        input_schema = (
            dict(params)
            if isinstance(params, dict)
            else {"type": "object", "properties": {}}
        )
        tool_def: dict[str, Any] = {
            "name": name,
            "input_schema": input_schema,
        }
        if desc:
            tool_def["description"] = desc
        anthropic_tools.append(tool_def)

    forced = str(forced_tool or "").strip()
    tool_choice: dict[str, Any] = (
        {"type": "tool", "name": forced} if forced else {"type": "auto"}
    )
    return {
        "tools": anthropic_tools,
        "tool_choice": tool_choice,
    }


def _parse_json_dict(raw: Any) -> dict[str, Any] | None:
    if isinstance(raw, dict):
        return raw
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text:
        return None
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text, count=1, flags=re.IGNORECASE)
        text = re.sub(r"\s*```\s*$", "", text, count=1).strip()
    try:
        parsed = json.loads(text)
        if isinstance(parsed, dict):
            return parsed
    except json.JSONDecodeError:
        pass
    start = text.find("{")
    end = text.rfind("}")
    if 0 <= start < end:
        try:
            parsed = json.loads(text[start : end + 1])
            if isinstance(parsed, dict):
                return parsed
        except json.JSONDecodeError:
            return None
    return None


def _extract_anthropic(data: dict[str, Any]) -> dict[str, Any] | None:
    blocks = data.get("content")
    if not isinstance(blocks, list):
        return None
    text_parts: list[str] = []
    for block in blocks:
        if not isinstance(block, dict):
            if isinstance(block, str):
                text_parts.append(block)
            continue
        btype = str(block.get("type") or "").strip().lower()
        if btype == "tool_use":
            parsed = _parse_json_dict(block.get("input"))
            if parsed is not None:
                return parsed
        elif btype == "text" and isinstance(block.get("text"), str):
            text_parts.append(block["text"])
    if text_parts:
        return _parse_json_dict("".join(text_parts))
    return None


def _extract_openai(data: dict[str, Any]) -> dict[str, Any] | None:
    choices = data.get("choices")
    if not isinstance(choices, list) or not choices:
        return None
    first = choices[0]
    if not isinstance(first, dict):
        return None
    message = first.get("message")
    if not isinstance(message, dict):
        return None

    tool_calls = message.get("tool_calls")
    if isinstance(tool_calls, list):
        for tc in tool_calls:
            if not isinstance(tc, dict):
                continue
            fn = tc.get("function")
            if isinstance(fn, dict):
                parsed = _parse_json_dict(fn.get("arguments"))
                if parsed is not None:
                    return parsed

    return _parse_json_dict(message.get("content"))


def extract_structured_response(
    data: dict[str, Any],
    *,
    provider: str = "openai",
) -> dict[str, Any] | None:
    """从 OpenAI / Anthropic 响应中提取结构化 JSON，自动兜底到文本 JSON 解析。"""
    if not isinstance(data, dict):
        return None
    prov = (provider or "openai").strip().lower()
    if prov == "anthropic":
        res = _extract_anthropic(data)
        if res is not None:
            return res
        return _extract_openai(data)
    res = _extract_openai(data)
    if res is not None:
        return res
    return _extract_anthropic(data)


def is_structured_unsupported_error(status_code: int, body_text: str) -> bool:
    """判断网关/模型是否因不支持 ``response_format`` / ``tools`` 而拒绝请求。"""
    if status_code not in (400, 404, 422, 501):
        return False
    low = (body_text or "").strip().lower()
    if not low:
        return False
    return any(marker in low for marker in _UNSUPPORTED_MARKERS)
