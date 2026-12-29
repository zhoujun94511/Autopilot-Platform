"""OpenAI 兼容 Chat Completions 客户端（多厂商推理档位 / 空内容重试）。

- 空 content / 5xx / 网络错误有限次退避重试
- 推理参数经 ``provider_profile.apply_reasoning_to_body`` 映射
- DeepSeek flash 默认显式 disabled；不静默 remap 旧模型名
"""

from __future__ import annotations

import asyncio
import json
import logging
import random
import threading
import time
import weakref
from typing import Any, AsyncIterator, Iterator

import httpx

from . import ai_config
from . import ai_usage
from .provider_profile import (
    apply_max_output_tokens,
    apply_reasoning_to_body,
    apply_verbosity_to_body,
    detect_provider,
    should_omit_temperature,
)

log = logging.getLogger("autopilot_platform.platform.ai")

_ANTHROPIC_VERSION = "2023-06-01"

_ORIG_HTTPX_CLIENT = httpx.Client
_ORIG_HTTPX_ASYNC_CLIENT = httpx.AsyncClient
_POOL_LIMITS = httpx.Limits(max_connections=64, max_keepalive_connections=16)
_MAX_POOLED_CLIENTS = 16
_SYNC_CLIENTS_LOCK = threading.Lock()
_SYNC_CLIENTS: dict[float, httpx.Client] = {}
_ASYNC_CLIENTS: weakref.WeakKeyDictionary[
    asyncio.AbstractEventLoop, dict[float, httpx.AsyncClient]
] = weakref.WeakKeyDictionary()


def _get_sync_client(timeout_s: float) -> tuple[httpx.Client, bool]:
    """返回 (client, should_close)。真实 httpx.Client 走连接池复用，monkeypatch 时走短生命周期。"""
    if httpx.Client is not _ORIG_HTTPX_CLIENT:
        return httpx.Client(timeout=timeout_s), True
    key = round(float(timeout_s), 3)
    with _SYNC_CLIENTS_LOCK:
        client = _SYNC_CLIENTS.get(key)
        if client is not None and not client.is_closed:
            return client, False
        if len(_SYNC_CLIENTS) >= _MAX_POOLED_CLIENTS:
            # 避免直接 close() 正在被其他线程使用的客户端；仅从池中逐出等待 GC，或直接返回短生命周期客户端
            return httpx.Client(timeout=timeout_s, limits=_POOL_LIMITS), True
        client = httpx.Client(timeout=timeout_s, limits=_POOL_LIMITS)
        _SYNC_CLIENTS[key] = client
        return client, False


def _get_async_client(timeout_s: float) -> tuple[httpx.AsyncClient, bool]:
    """按当前事件循环复用 httpx.AsyncClient（loop 关闭后自动随 WeakKeyDictionary 释放）。"""
    if httpx.AsyncClient is not _ORIG_HTTPX_ASYNC_CLIENT:
        return httpx.AsyncClient(timeout=timeout_s), True
    loop = asyncio.get_running_loop()
    bucket = _ASYNC_CLIENTS.setdefault(loop, {})
    key = round(float(timeout_s), 3)
    client = bucket.get(key)
    if client is not None and not client.is_closed:
        return client, False
    if len(bucket) >= _MAX_POOLED_CLIENTS:
        return httpx.AsyncClient(timeout=timeout_s, limits=_POOL_LIMITS), True
    client = httpx.AsyncClient(timeout=timeout_s, limits=_POOL_LIMITS)
    bucket[key] = client
    return client, False


def _is_anthropic_provider(model: str | None = None) -> bool:
    return (
        detect_provider(
            ai_config.ai_provider(),
            model or ai_config.ai_model(),
            ai_config.ai_base_url(),
        )
        == "anthropic"
    )


def _anthropic_messages_url(base_url: str) -> str:
    clean = (base_url or "https://api.anthropic.com").rstrip("/")
    if clean.endswith("/v1"):
        return f"{clean}/messages"
    return f"{clean}/v1/messages"


def _to_anthropic_content(content: Any) -> Any:
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return str(content or "")
    blocks: list[dict[str, Any]] = []
    for part in content:
        if not isinstance(part, dict):
            continue
        ptype = part.get("type")
        if ptype == "text":
            blocks.append({"type": "text", "text": str(part.get("text") or "")})
        elif ptype == "image_url":
            url = str(((part.get("image_url") or {}).get("url")) or "")
            if url.startswith("data:") and ";base64," in url:
                header, b64 = url.split(";base64,", 1)
                media_type = header[5:] or "image/png"
                blocks.append(
                    {
                        "type": "image",
                        "source": {
                            "type": "base64",
                            "media_type": media_type,
                            "data": b64,
                        },
                    }
                )
            elif url:
                blocks.append({"type": "image", "source": {"type": "url", "url": url}})
    return blocks or ""


_HARD_MAX_OUTPUT_TOKENS = 32768


def _clamp_max_tokens(max_tokens: int | None) -> int:
    configured = ai_config.ai_max_tokens()
    if max_tokens is None:
        return configured
    ceiling = max(configured, _HARD_MAX_OUTPUT_TOKENS)
    return max(1, min(int(max_tokens), ceiling))


def _merge_anthropic_content(left: Any, right: Any) -> Any:
    if isinstance(left, str) and isinstance(right, str):
        if left and right:
            return "\n\n".join((left, right))
        return left or right
    left_blocks = (
        list(left)
        if isinstance(left, list)
        else ([{"type": "text", "text": str(left)}] if str(left or "") else [])
    )
    right_blocks = (
        list(right)
        if isinstance(right, list)
        else ([{"type": "text", "text": str(right)}] if str(right or "") else [])
    )
    return left_blocks + right_blocks or ""


def _build_anthropic_body(
    *,
    messages: list[dict[str, Any]],
    model: str | None = None,
    temperature: float | None = None,
    max_tokens: int | None = None,
) -> dict[str, Any]:
    resolved_model = (model or "").strip() or ai_config.ai_model()
    resolved_max = _clamp_max_tokens(max_tokens)
    system_parts: list[str] = []
    converted: list[dict[str, Any]] = []
    for msg in messages:
        role = str(msg.get("role") or "user").strip().lower()
        raw_content = msg.get("content")
        if role == "system":
            if isinstance(raw_content, str) and raw_content.strip():
                system_parts.append(raw_content.strip())
            continue
        norm_role = "assistant" if role == "assistant" else "user"
        content_val = _to_anthropic_content(raw_content)
        if not converted and norm_role == "assistant":
            continue
        if converted and converted[-1]["role"] == norm_role:
            converted[-1]["content"] = _merge_anthropic_content(
                converted[-1]["content"], content_val
            )
        else:
            converted.append({"role": norm_role, "content": content_val})

    body: dict[str, Any] = {
        "model": resolved_model,
        "max_tokens": resolved_max,
        "messages": converted or [{"role": "user", "content": ""}],
    }
    if system_parts:
        body["system"] = "\n\n".join(system_parts)
    if not should_omit_temperature("anthropic", resolved_model):
        temp = (
            ai_config.ai_temperature()
            if temperature is None
            else _clamp_temperature(temperature)
        )
        body["temperature"] = temp
    return body


def _extract_anthropic_content(data: dict[str, Any]) -> str:
    blocks = data.get("content")
    if not isinstance(blocks, list):
        raise ValueError(f"Anthropic 响应结构异常: {data!r}")
    texts = [
        str(b.get("text") or "")
        for b in blocks
        if isinstance(b, dict) and b.get("type") == "text" and b.get("text")
    ]
    joined = "".join(texts)
    if joined.strip():
        return joined
    stop_reason = str(data.get("stop_reason") or "n/a")
    raise ValueError(f"empty_content finish_reason={stop_reason}")


def _extract_message_content(data: dict[str, Any]) -> str:
    if isinstance(data.get("content"), list) and "choices" not in data:
        return _extract_anthropic_content(data)
    try:
        msg = data["choices"][0]["message"]
    except (KeyError, IndexError, TypeError) as exc:
        raise ValueError(f"模型响应结构异常: {data!r}") from exc
    content = msg.get("content")
    if isinstance(content, str) and content.strip():
        return content
    # thinking 模式下 CoT 在 reasoning_content，最终答案仍应在 content；
    # 用例生成要 JSON，不能把推理链当正文。
    finish = ""
    try:
        finish = str(data["choices"][0].get("finish_reason") or "")
    except (KeyError, IndexError, TypeError):
        pass
    raise ValueError(f"empty_content finish_reason={finish or 'n/a'}")


def _clamp_temperature(value: float) -> float:
    return max(0.0, min(2.0, float(value)))


def _build_chat_body(
    *,
    messages: list[dict[str, Any]],
    model: str | None = None,
    temperature: float | None = None,
    max_tokens: int | None = None,
) -> dict[str, Any]:
    resolved_model = (model or "").strip() or ai_config.ai_model()
    hint = ai_config.ai_model_deprecation_hint(resolved_model)
    if hint:
        log.warning("%s", hint)

    resolved_max = _clamp_max_tokens(max_tokens)
    body: dict[str, Any] = {
        "model": resolved_model,
        "messages": messages,
    }
    apply_max_output_tokens(body, resolved_model, resolved_max)

    provider = ai_config.ai_provider()
    effort = ai_config.ai_reasoning_effort()
    ds_override = None
    mapped_effort = effort
    if provider == "deepseek":
        ds_override = ai_config.resolve_deepseek_thinking_for_model(resolved_model)
        # pro 默认开思考时，effort=none 仍需写入官方 high
        if ds_override and effort == "none":
            mapped_effort = "high"

    apply_reasoning_to_body(
        body,
        provider=provider,
        model=resolved_model,
        effort=mapped_effort,
        base_url=ai_config.ai_base_url(),
        deepseek_thinking_override=ds_override,
    )
    apply_verbosity_to_body(
        body,
        provider=provider,
        model=resolved_model,
        verbosity=ai_config.ai_verbosity(),
        base_url=ai_config.ai_base_url(),
    )

    thinking_on = body.get("thinking") == {"type": "enabled"}
    # 先写推理字段，再决定 temperature（DeepSeek thinking 时官方无效，省略）
    if not should_omit_temperature(
        provider, resolved_model, thinking_enabled=bool(thinking_on)
    ):
        temp = (
            ai_config.ai_temperature()
            if temperature is None
            else _clamp_temperature(temperature)
        )
        if temp >= 0.7:
            log.warning(
                "temperature=%.2f 偏高，角色约束可能变弱（值来自运维或请求覆盖）",
                temp,
            )
        body["temperature"] = temp
    return body


def chat_completions(
    messages: list[dict[str, Any]],
    *,
    timeout: float | None = None,
    model: str | None = None,
    temperature: float | None = None,
    max_tokens: int | None = None,
    max_attempts: int | None = None,
    usage_source: str = "chat",
) -> str:
    """POST /chat/completions，返回 message content 文本。

    ``usage_source`` 区分用量归属（chat / codegen / …），便于账单按入口拆分。
    """
    if not ai_config.ai_enabled():
        raise RuntimeError("AI API Key 未配置")

    ai_usage.check_budget_before_call()

    use_anthropic = _is_anthropic_provider(model)
    if use_anthropic:
        url = _anthropic_messages_url(ai_config.ai_base_url())
        headers = {
            "x-api-key": ai_config.ai_api_key(),
            "anthropic-version": _ANTHROPIC_VERSION,
            "Content-Type": "application/json",
        }
        body = _build_anthropic_body(
            messages=messages,
            model=model,
            temperature=temperature,
            max_tokens=max_tokens,
        )
    else:
        url = f"{ai_config.ai_base_url().rstrip('/')}/chat/completions"
        headers = {
            "Authorization": f"Bearer {ai_config.ai_api_key()}",
            "Content-Type": "application/json",
        }
        body = _build_chat_body(
            messages=messages,
            model=model,
            temperature=temperature,
            max_tokens=max_tokens,
        )
    timeout_s = float(timeout if timeout is not None else ai_config.ai_timeout_sec())
    attempts = (
        max(1, min(5, int(max_attempts)))
        if max_attempts is not None
        else ai_config.ai_chat_max_attempts()
    )
    last_exc: Exception | None = None

    for attempt in range(1, attempts + 1):
        try:
            client, should_close = _get_sync_client(timeout_s)
            if should_close:
                with client:
                    resp = client.post(url, headers=headers, json=body)
            else:
                resp = client.post(url, headers=headers, json=body)
            if resp.status_code >= 500:
                raise httpx.HTTPStatusError(
                    f"server error {resp.status_code}",
                    request=resp.request,
                    response=resp,
                )
            if resp.status_code >= 400:
                # 4xx 不重试
                resp.raise_for_status()
            data = resp.json()
            payload = data if isinstance(data, dict) else {}
            content = _extract_message_content(payload)
            ai_usage.record_usage(
                ai_usage.extract_usage(payload),
                source=usage_source or "chat",
                model=str(body.get("model") or ""),
            )
            try:
                from ..core import metrics as mc_metrics  # 延迟：metrics 会 import ai_usage，避免与本模块循环

                u = ai_usage.extract_usage(payload)
                if u["total_tokens"] or u["prompt_tokens"] or u["cached_tokens"]:
                    kind_to_key = {
                        "prompt": "prompt_tokens",
                        "completion": "completion_tokens",
                        "cached": "cached_tokens",
                        "cache_miss": "cache_miss_tokens",
                        "total": "total_tokens",
                    }
                    for kind, key in kind_to_key.items():
                        amount = float(u.get(key) or 0)
                        if amount:
                            mc_metrics.inc(
                                "mc_ai_tokens_total",
                                labels={"kind": kind},
                                amount=amount,
                            )
                    mc_metrics.inc("mc_ai_chat_calls_total", amount=1.0)
            except (ImportError, AttributeError, TypeError, ValueError, RuntimeError):
                pass
            return content
        except ValueError as exc:
            # empty content
            last_exc = exc
            if "empty_content" not in str(exc):
                raise
            if attempt >= attempts:
                break
            delay = 0.3 * (2 ** (attempt - 1)) + random.uniform(0, 0.15)
            log.warning(
                "AI empty content, retry %s/%s after %.2fs (%s)",
                attempt,
                attempts,
                delay,
                ai_config.ai_provider(),
            )
            time.sleep(delay)
        except (httpx.HTTPStatusError, httpx.RequestError) as exc:
            last_exc = exc
            status = int(getattr(getattr(exc, "response", None), "status_code", 0) or 0)
            if status and 400 <= status < 500:
                raise
            if attempt >= attempts:
                break
            delay = 0.3 * (2 ** (attempt - 1)) + random.uniform(0, 0.15)
            log.warning(
                "AI transient error, retry %s/%s after %.2fs: %s",
                attempt,
                attempts,
                delay,
                exc,
            )
            time.sleep(delay)

    assert last_exc is not None
    raise last_exc


def _extract_stream_delta(data: dict[str, Any]) -> str:
    """从 OpenAI-compatible 或 Anthropic Messages SSE chunk 取出 content delta。"""
    if data.get("type") == "content_block_delta":
        delta = data.get("delta") or {}
        if isinstance(delta, dict) and delta.get("type") == "text_delta":
            text = delta.get("text")
            if isinstance(text, str) and text:
                return text
        return ""
    try:
        delta = data["choices"][0].get("delta") or {}
    except (KeyError, IndexError, TypeError):
        return ""
    content = delta.get("content")
    if isinstance(content, str) and content:
        return content
    return ""


def _extract_stream_usage(data: dict[str, Any]) -> dict[str, int]:
    if data.get("type") == "message_start" and isinstance(data.get("message"), dict):
        return ai_usage.extract_usage(data["message"])
    return ai_usage.extract_usage(data)


def _merge_stream_usage(
    prev: dict[str, int] | None, cur: dict[str, int]
) -> dict[str, int]:
    """合并流式分片 usage（如 Anthropic message_start 携带 input/cache，message_delta 仅带 output）。"""
    if prev is None:
        return dict(cur)
    merged = dict(prev)
    for k in (
        "prompt_tokens",
        "cached_tokens",
        "cache_miss_tokens",
        "cache_write_tokens",
    ):
        val = int(cur.get(k) or 0)
        if val > 0:
            merged[k] = val
    comp = int(cur.get("completion_tokens") or 0)
    if comp > 0:
        merged["completion_tokens"] = max(int(prev.get("completion_tokens") or 0), comp)
    merged["total_tokens"] = max(
        int(cur.get("total_tokens") or 0),
        int(merged.get("prompt_tokens") or 0) + int(merged.get("completion_tokens") or 0),
    )
    return merged


def _prepare_stream_request(
    messages: list[dict[str, Any]],
    *,
    model: str | None = None,
    temperature: float | None = None,
    max_tokens: int | None = None,
) -> tuple[str, dict[str, str], dict[str, Any]]:
    use_anthropic = _is_anthropic_provider(model)
    if use_anthropic:
        url = _anthropic_messages_url(ai_config.ai_base_url())
        headers = {
            "x-api-key": ai_config.ai_api_key(),
            "anthropic-version": _ANTHROPIC_VERSION,
            "Content-Type": "application/json",
            "Accept": "text/event-stream",
        }
        body = _build_anthropic_body(
            messages=messages,
            model=model,
            temperature=temperature,
            max_tokens=max_tokens,
        )
    else:
        url = f"{ai_config.ai_base_url().rstrip('/')}/chat/completions"
        headers = {
            "Authorization": f"Bearer {ai_config.ai_api_key()}",
            "Content-Type": "application/json",
            "Accept": "text/event-stream",
        }
        body = _build_chat_body(
            messages=messages,
            model=model,
            temperature=temperature,
            max_tokens=max_tokens,
        )
    if not use_anthropic:
        body["stream_options"] = {"include_usage": True}
    body["stream"] = True
    return url, headers, body


def _emit_stream_usage(last_usage: dict[str, int] | None, model_name: str) -> None:
    usage_for_record = last_usage or {
        "prompt_tokens": 0,
        "completion_tokens": 0,
        "total_tokens": 0,
    }
    ai_usage.record_usage(
        usage_for_record,
        source="chat_stream",
        model=model_name,
    )
    try:
        from ..core import metrics as mc_metrics

        if (
            usage_for_record.get("total_tokens")
            or usage_for_record.get("prompt_tokens")
            or usage_for_record.get("cached_tokens")
        ):
            kind_to_key = {
                "prompt": "prompt_tokens",
                "completion": "completion_tokens",
                "cached": "cached_tokens",
                "cache_miss": "cache_miss_tokens",
                "total": "total_tokens",
            }
            for kind, key in kind_to_key.items():
                amount = float(usage_for_record.get(key) or 0)
                if amount:
                    mc_metrics.inc(
                        "mc_ai_tokens_total",
                        labels={"kind": kind},
                        amount=amount,
                    )
        mc_metrics.inc("mc_ai_chat_calls_total", amount=1.0)
    except (ImportError, AttributeError, TypeError, ValueError, RuntimeError):
        pass


def chat_completions_stream(
    messages: list[dict[str, Any]],
    *,
    timeout: float | None = None,
    model: str | None = None,
    temperature: float | None = None,
    max_tokens: int | None = None,
) -> Iterator[str]:
    """POST /chat/completions?stream=true，按 token/增量 yield content 文本。

    对齐 OpenAI-compatible SSE（DeepSeek / Gemini OpenAI 兼容层 / Qwen 等）。
    上游不支持或协议异常时抛出，由调用方决定是否降级到非流式。
    """
    if not ai_config.ai_enabled():
        raise RuntimeError("AI API Key 未配置")

    ai_usage.check_budget_before_call()
    url, headers, body = _prepare_stream_request(
        messages, model=model, temperature=temperature, max_tokens=max_tokens
    )
    timeout_s = float(timeout if timeout is not None else ai_config.ai_timeout_sec())

    yielded = False
    last_usage: dict[str, int] | None = None

    try:
        client, should_close = _get_sync_client(timeout_s)
        try:
            for attempt in range(2):
                with client.stream("POST", url, headers=headers, json=body) as resp:
                    if resp.status_code >= 400:
                        detail = ""
                        try:
                            detail = (resp.read() or b"").decode("utf-8", errors="replace")[:500]
                        except (OSError, httpx.HTTPError, TypeError, ValueError, AttributeError):
                            pass
                        if (
                            attempt == 0
                            and resp.status_code == 400
                            and "stream_options" in body
                            and "stream_options" in detail.lower()
                        ):
                            body = dict(body)
                            body.pop("stream_options", None)
                            continue
                        raise httpx.HTTPStatusError(
                            f"stream error {resp.status_code}: {detail}",
                            request=resp.request,
                            response=resp,
                        )
                    for line in resp.iter_lines():
                        if not line:
                            continue
                        raw = line.strip()
                        if raw.startswith("data:"):
                            raw = raw[5:].strip()
                        if not raw or raw == "[DONE]":
                            if raw == "[DONE]":
                                break
                            continue
                        try:
                            payload = json.loads(raw)
                        except json.JSONDecodeError:
                            continue
                        if not isinstance(payload, dict):
                            continue
                        u = _extract_stream_usage(payload)
                        if any(u.values()):
                            last_usage = _merge_stream_usage(last_usage, u)
                        piece = _extract_stream_delta(payload)
                        if piece:
                            yielded = True
                            yield piece
                break
        finally:
            if should_close:
                try:
                    client.close()
                except Exception:  # noqa: BLE001
                    pass

        if not yielded:
            raise ValueError("empty_stream_content")
    finally:
        if yielded or last_usage:
            _emit_stream_usage(last_usage, str(body.get("model") or ""))


async def chat_completions_stream_async(
    messages: list[dict[str, Any]],
    *,
    timeout: float | None = None,
    model: str | None = None,
    temperature: float | None = None,
    max_tokens: int | None = None,
) -> AsyncIterator[str]:
    """异步版 POST /chat/completions?stream=true（基于复用 httpx.AsyncClient.stream）。"""
    if not ai_config.ai_enabled():
        raise RuntimeError("AI API Key 未配置")

    ai_usage.check_budget_before_call()
    url, headers, body = _prepare_stream_request(
        messages, model=model, temperature=temperature, max_tokens=max_tokens
    )
    timeout_s = float(timeout if timeout is not None else ai_config.ai_timeout_sec())

    yielded = False
    last_usage: dict[str, int] | None = None

    try:
        client, should_close = _get_async_client(timeout_s)
        try:
            for attempt in range(2):
                async with client.stream("POST", url, headers=headers, json=body) as resp:
                    if resp.status_code >= 400:
                        detail = ""
                        try:
                            raw_err = await resp.aread()
                            detail = (raw_err or b"").decode("utf-8", errors="replace")[:500]
                        except (OSError, httpx.HTTPError, TypeError, ValueError, AttributeError):
                            pass
                        if (
                            attempt == 0
                            and resp.status_code == 400
                            and "stream_options" in body
                            and "stream_options" in detail.lower()
                        ):
                            body = dict(body)
                            body.pop("stream_options", None)
                            continue
                        raise httpx.HTTPStatusError(
                            f"stream error {resp.status_code}: {detail}",
                            request=resp.request,
                            response=resp,
                        )
                    async for line in resp.aiter_lines():
                        if not line:
                            continue
                        raw = line.strip()
                        if raw.startswith("data:"):
                            raw = raw[5:].strip()
                        if not raw or raw == "[DONE]":
                            if raw == "[DONE]":
                                break
                            continue
                        try:
                            payload = json.loads(raw)
                        except json.JSONDecodeError:
                            continue
                        if not isinstance(payload, dict):
                            continue
                        u = _extract_stream_usage(payload)
                        if any(u.values()):
                            last_usage = _merge_stream_usage(last_usage, u)
                        piece = _extract_stream_delta(payload)
                        if piece:
                            yielded = True
                            yield piece
                break
        finally:
            if should_close:
                try:
                    await client.aclose()
                except Exception:  # noqa: BLE001
                    pass

        if not yielded:
            raise ValueError("empty_stream_content")
    finally:
        if yielded or last_usage:
            _emit_stream_usage(last_usage, str(body.get("model") or ""))


_ORIG_CHAT_COMPLETIONS_STREAM = chat_completions_stream
