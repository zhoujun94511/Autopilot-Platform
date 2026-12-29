"""Python 自定义关键字插件加载器（基于 ``importlib.metadata.entry_points``）。

第三方包可在 ``pyproject.toml`` 中声明::

    [project.entry-points."autopilot.keywords"]
    my_plugin = "my_pkg.keywords:register"

加载器会自动发现并调用每个插件的 ``register(REGISTRY)``（或直接调用可调用对象），
单个插件异常会被隔离记录，不会导致 IDE 或 Runner 崩溃。

注意：插件实现务必通过入参 ``registry`` 注册关键字（切勿硬编码 import 特定仓的
``REGISTRY``），以确保在 IDE、``autopilot-core`` wheel 与 Platform ``ap/`` 过渡期
均注册到当前活跃注册表；注册后 IDE 目录（``keyword_meta.load_catalog``）会自动
合成 ``Plugin`` 分类元数据供界面搜索和参数表单展示。
"""

from __future__ import annotations

import importlib.metadata
import logging
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable

from .registry import REGISTRY

logger = logging.getLogger(__name__)

PLUGIN_ENTRY_POINT_GROUP = "autopilot.keywords"

# 已成功加载的插件集合：(group, entry_point_name)，保证幂等
_LOADED_PLUGINS: set[tuple[str, str]] = set()


@dataclass
class PluginLoadResult:
    """关键字插件加载结果摘要。"""

    loaded: list[str] = field(default_factory=list)
    failed: list[tuple[str, str]] = field(default_factory=list)


def reset_loaded_plugins() -> None:
    """清空已加载插件缓存（主要用于单元测试隔离）。"""
    _LOADED_PLUGINS.clear()


def _discover_entry_points(
    group: str,
    entry_points_fn: Callable[..., Iterable[Any]] | None,
) -> list[Any]:
    fn = entry_points_fn if entry_points_fn is not None else importlib.metadata.entry_points
    raw = fn(group=group)
    return list(raw)


def load_keyword_plugins(
    *,
    group: str = PLUGIN_ENTRY_POINT_GROUP,
    entry_points_fn: Callable[..., Iterable[Any]] | None = None,
) -> PluginLoadResult:
    """发现并加载 ``entry_points`` 声明的自定义关键字插件。

    - 单个插件加载或注册抛出异常时仅记录 warning 并写入 ``result.failed``，不中断其余插件。
    - 同一 ``(group, ep.name)`` 仅成功加载一次，重复调用具备幂等性。
    """
    result = PluginLoadResult()
    try:
        entries = _discover_entry_points(group, entry_points_fn)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Failed to discover keyword plugins in group %r: %s", group, exc)
        result.failed.append(("<discovery>", str(exc)))
        return result

    for ep in entries:
        ep_name = str(getattr(ep, "name", "") or "<unnamed>")
        cache_key = (group, ep_name)
        if cache_key in _LOADED_PLUGINS:
            continue
        try:
            target = ep.load()
            register_fn = getattr(target, "register", None)
            if callable(register_fn):
                register_fn(REGISTRY)
            elif callable(target):
                target(REGISTRY)
            else:
                raise TypeError(
                    f"Plugin entry point {ep_name!r} must be callable or expose register(registry)"
                )
        except Exception as exc:  # noqa: BLE001
            logger.warning("Failed to load keyword plugin %r: %s", ep_name, exc)
            result.failed.append((ep_name, str(exc)))
            continue
        _LOADED_PLUGINS.add(cache_key)
        result.loaded.append(ep_name)

    return result
