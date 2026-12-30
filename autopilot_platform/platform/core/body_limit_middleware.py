"""Pure-ASGI request body size guard for upload routes.

Rejects oversized uploads *before* Starlette parses/spools the multipart body:
* ``Content-Length`` above the route limit -> immediate 413 (handler never runs);
* absent/chunked length -> the ``receive`` channel is counted and the request is
  aborted with 413 once the limit is exceeded. Bodies are never buffered here.
"""

from __future__ import annotations

import json
import re
from collections.abc import Awaitable, Callable, MutableMapping
from typing import Any

# multipart framing / form fields allowance on top of the file limit
MULTIPART_OVERHEAD_BYTES = 1024 * 1024

_API = r"/api/v1"


def _mb_limit(fn_name: str) -> int:
    from . import settings

    mb = int(getattr(settings, fn_name)() or 0)
    return mb * 1024 * 1024 if mb > 0 else 0


# (compiled path regex, settings function returning the limit in MB)
UPLOAD_ROUTES: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(rf"^{_API}/artifacts/?$"), "artifact_max_mb"),
    (re.compile(rf"^{_API}/app-builds/?$"), "app_build_max_mb"),
    (re.compile(rf"^{_API}/jobs/[^/]+/report/?$"), "job_report_max_mb"),
)

_UPLOAD_METHODS = frozenset({"POST", "PUT"})


def resolve_body_limit(path: str, method: str) -> int:
    """Return max body bytes (incl. overhead) for an upload route, 0 if unlimited/not an upload."""
    if method.upper() not in _UPLOAD_METHODS:
        return 0
    for pattern, fn_name in UPLOAD_ROUTES:
        if pattern.match(path):
            base = _mb_limit(fn_name)
            return base + MULTIPART_OVERHEAD_BYTES if base > 0 else 0
    return 0


class BodyLimitMiddleware:
    def __init__(self, app: Callable[..., Awaitable[Any]]) -> None:
        self.app = app

    async def __call__(self, scope: MutableMapping[str, Any], receive, send) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return
        limit = resolve_body_limit(str(scope.get("path") or ""), str(scope.get("method") or ""))
        if limit <= 0:
            await self.app(scope, receive, send)
            return

        declared: int | None = None
        for key, value in scope.get("headers") or []:
            if key.lower() == b"content-length":
                try:
                    declared = int(value.decode("latin-1").strip())
                except ValueError:
                    declared = None
                break

        if declared is not None and declared > limit:
            await self._reject(send, limit)
            return

        state = {"received": 0, "rejected": False}

        async def limited_receive() -> MutableMapping[str, Any]:
            if state["rejected"]:
                return {"type": "http.disconnect"}
            message = await receive()
            if message.get("type") == "http.request":
                state["received"] += len(message.get("body") or b"")
                if state["received"] > limit:
                    state["rejected"] = True
                    await self._reject(send, limit)
                    return {"type": "http.disconnect"}
            return message

        async def guarded_send(message: MutableMapping[str, Any]) -> None:
            if state["rejected"]:
                return  # 413 already sent; drop whatever the app emits afterwards
            await send(message)

        await self.app(scope, limited_receive, guarded_send)

    @staticmethod
    async def _reject(send, limit: int) -> None:
        body = json.dumps(
            {"detail": f"Request body too large (max {limit // (1024 * 1024)} MB)"}
        ).encode("utf-8")
        await send(
            {
                "type": "http.response.start",
                "status": 413,
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"content-length", str(len(body)).encode("ascii")),
                    (b"connection", b"close"),
                ],
            }
        )
        await send({"type": "http.response.body", "body": body})
