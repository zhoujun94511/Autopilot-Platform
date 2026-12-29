"""按租户/操作者维度的纯 ASGI API 限流中间件。

受 ``MC_API_RATE_LIMIT_PER_MIN`` 环境变量控制（默认 ``0`` = 关闭，不影响现有测试）。
开启后跳过健康检查/指标端点与 ``OPTIONS`` 预检，按 Bearer token 哈希前缀或客户端 IP
调用 ``get_backplane().sliding_window_allow``，注入 ``X-RateLimit-*`` 响应头并在超限时
返回 HTTP 429 JSON 与 ``Retry-After``。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
from typing import Any, Awaitable, Callable, MutableMapping

from .redis_backplane import get_backplane
from .request_context import client_ip_from_scope

_SKIP_PATHS = frozenset({"/health", "/healthz", "/readyz", "/metrics"})
_WINDOW_SECONDS = 60


def _configured_rate_limit_per_min() -> int:
    raw = (os.environ.get("MC_API_RATE_LIMIT_PER_MIN") or "").strip()
    if not raw:
        return 0
    try:
        value = int(raw)
    except ValueError:
        return 0
    return value if value > 0 else 0


def _token_rate_limit_key(scope: MutableMapping[str, Any]) -> str | None:
    for key, val in scope.get("headers") or []:
        if key.lower() == b"authorization":
            raw = val.decode("latin-1", errors="replace").strip()
            if raw.lower().startswith("bearer "):
                token = raw[7:].strip()
                if token:
                    digest = hashlib.sha256(token.encode("utf-8")).hexdigest()[:16]
                    return f"tok:{digest}"
            break
    return None


def _rate_limit_keys(scope: MutableMapping[str, Any]) -> list[str]:
    """Always enforce an IP-dimension key alongside any Bearer token key."""
    ip = client_ip_from_scope(scope)
    tok_key = _token_rate_limit_key(scope)
    if tok_key is not None:
        return [f"ip:bearer:{ip}", tok_key]
    return [f"ip:{ip}"]


async def _allow_key(key: str, *, limit: int, window_s: int) -> tuple[bool, int, int]:
    backplane = get_backplane()
    if backplane.is_redis_enabled():
        return await asyncio.to_thread(
            backplane.sliding_window_allow,
            key,
            limit=limit,
            window_s=window_s,
        )
    return backplane.sliding_window_allow(
        key,
        limit=limit,
        window_s=window_s,
    )


class ApiRateLimitMiddleware:
    """纯 ASGI 滑动窗口 API 限流中间件。"""

    def __init__(self, app: Callable[..., Awaitable[Any]]) -> None:
        self.app = app

    async def __call__(self, scope: MutableMapping[str, Any], receive, send) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        limit = _configured_rate_limit_per_min()
        if limit <= 0:
            await self.app(scope, receive, send)
            return

        method = str(scope.get("method") or "").upper()
        path = str(scope.get("path") or "/")
        if method == "OPTIONS" or path in _SKIP_PATHS:
            await self.app(scope, receive, send)
            return

        allowed = True
        remaining = limit
        retry_after = 0
        for key in _rate_limit_keys(scope):
            key_allowed, key_remaining, key_retry = await _allow_key(
                key,
                limit=limit,
                window_s=_WINDOW_SECONDS,
            )
            if not key_allowed:
                allowed = False
                remaining = 0
                retry_after = key_retry
                break
            remaining = min(remaining, key_remaining)

        if not allowed:
            body = json.dumps(
                {
                    "detail": "Rate limit exceeded",
                    "code": "rate_limit_exceeded",
                    "retry_after": retry_after,
                },
                separators=(",", ":"),
            ).encode("utf-8")
            headers = [
                (b"content-type", b"application/json"),
                (b"content-length", str(len(body)).encode("latin-1")),
                (b"retry-after", str(retry_after).encode("latin-1")),
                (b"x-ratelimit-limit", str(limit).encode("latin-1")),
                (b"x-ratelimit-remaining", b"0"),
            ]
            await send(
                {
                    "type": "http.response.start",
                    "status": 429,
                    "headers": headers,
                }
            )
            await send(
                {
                    "type": "http.response.body",
                    "body": body,
                    "more_body": False,
                }
            )
            return

        async def send_wrapper(message: MutableMapping[str, Any]) -> None:
            if message.get("type") == "http.response.start":
                resp_headers = list(message.get("headers") or [])
                present = {k.lower() for k, _ in resp_headers}
                if b"x-ratelimit-limit" not in present:
                    resp_headers.append((b"x-ratelimit-limit", str(limit).encode("latin-1")))
                if b"x-ratelimit-remaining" not in present:
                    resp_headers.append(
                        (b"x-ratelimit-remaining", str(remaining).encode("latin-1"))
                    )
                message = {**message, "headers": resp_headers}
            await send(message)

        await self.app(scope, receive, send_wrapper)
