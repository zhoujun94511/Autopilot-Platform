"""Platform 基址与 CORS 派生 URL（再导出 ``autopilot_platform.core.urls`` 真源）。"""

from __future__ import annotations

from autopilot_platform.core.urls import (
    _loopback_host,
    default_cors_origins,
    platform_base_url,
    platform_host,
    platform_port,
)

__all__ = [
    "_loopback_host",
    "default_cors_origins",
    "platform_base_url",
    "platform_host",
    "platform_port",
]
