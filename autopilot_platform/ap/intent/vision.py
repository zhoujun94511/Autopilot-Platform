"""可选视觉解析钩子（契约预留 resolver=vision）。

默认关闭（``AUTOPILOT_INTENT_VISION=0``）。
开启后加载 ``autopilot.intent.vision_plugin``（截图 + 多模态 API）。
"""

from __future__ import annotations

import logging
import threading
from typing import Any

from .config import intent_vision_enabled, vision_max_calls_per_case

log = logging.getLogger(__name__)

_budget_lock = threading.Lock()
_standalone = threading.local()


def vision_enabled() -> bool:
    return intent_vision_enabled()


def reset_vision_call_budget(ctx: Any = None) -> None:
    """Use the execution context shared by all steps of this case, including watchdog threads."""
    with _budget_lock:
        _set_count(ctx, 0)


def _set_count(ctx: Any, count: int) -> None:
    if ctx is None:
        _standalone.calls = count
    else:
        ctx.set_var("__intent_vision_calls__", count)


def vision_calls_used(ctx: Any = None) -> int:
    if ctx is None:
        return getattr(_standalone, "calls", 0)
    return int(ctx.get_var("__intent_vision_calls__") or 0)


def _take_vision_call(ctx: Any = None) -> bool:
    cap = vision_max_calls_per_case()
    with _budget_lock:
        count = vision_calls_used(ctx)
        if 0 < cap <= count:
            return False
        _set_count(ctx, count + 1)
        return True


def vision_candidates(
    *,
    action: str,
    target: str,
    value: str,
    platform: str,
    ctx: Any = None,
    enhanced: bool | None = None,
) -> list[dict[str, Any]]:
    if not vision_enabled():
        return []
    if not _take_vision_call(ctx):
        return []
    try:
        from . import vision_plugin  # type: ignore
    except ImportError:
        log.debug("vision enabled but vision_plugin not installed")
        return []
    propose = getattr(vision_plugin, "propose_candidates", None)
    if not callable(propose):
        return []
    try:
        rows = propose(
            action=action,
            target=target,
            value=value,
            platform=platform,
            ctx=ctx,
            enhanced=enhanced,
        )
    except Exception as exc:  # noqa: BLE001
        log.warning("vision_plugin failed: %s", exc)
        return []
    out: list[dict[str, Any]] = []
    if not isinstance(rows, (list, tuple)):
        return []
    for c in rows:
        if not isinstance(c, dict) or not c.get("keyword_id"):
            continue
        item = dict(c)
        item.setdefault("resolver", "vision")
        item.setdefault("score", 0.4)
        out.append(item)
    return out
