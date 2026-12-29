"""Redis 实时背板抽象（无外部依赖的进程内回退）。

受 ``MC_REDIS_URL`` 环境变量控制：
- 未配置时完全走进程内线程安全实现，零外部依赖；
- 配置后延迟导入可选 ``redis`` 包，提供跨 worker 的滑动窗口限流与 Pub/Sub 广播。
"""

from __future__ import annotations

import json
import logging
import math
import os
import threading
import time
import uuid
from collections import deque
from typing import Any

log = logging.getLogger("autopilot_platform.platform.redis_backplane")

_MAX_MEMORY_BUCKETS = 10000


class RedisBackplane:
    """可选 Redis 背板：提供滑动窗口限流与 JSON Pub/Sub。"""

    def __init__(
        self,
        redis_url: str | None = None,
        *,
        client: Any | None = None,
    ) -> None:
        self._lock = threading.Lock()
        self._windows: dict[str, deque[float]] = {}
        self._redis_errors: tuple[type[BaseException], ...] = (
            OSError,
            RuntimeError,
            ValueError,
            TypeError,
        )
        self._client: Any | None = None

        if client is not None:
            self._client = client
            return

        url = (
            (os.environ.get("MC_REDIS_URL") or "").strip()
            if redis_url is None
            else (redis_url or "").strip()
        )
        if not url:
            return

        try:
            import redis  # type: ignore[import-not-found]
        except ImportError:
            log.warning(
                "MC_REDIS_URL is set but optional package 'redis' is not installed; "
                "falling back to in-memory backplane."
            )
            return

        redis_err = getattr(getattr(redis, "exceptions", None), "RedisError", None)
        if isinstance(redis_err, type) and issubclass(redis_err, BaseException):
            self._redis_errors = (*self._redis_errors, redis_err)

        try:
            self._client = redis.Redis.from_url(
                url,
                decode_responses=True,
                socket_connect_timeout=2,
                socket_timeout=2,
            )
        except self._redis_errors as exc:
            log.warning("Failed to initialize Redis client; using in-memory fallback: %s", exc)
            self._client = None

    def is_redis_enabled(self) -> bool:
        return self._client is not None

    def _memory_sliding_window_allow(
        self,
        key: str,
        *,
        limit: int,
        window_s: int,
    ) -> tuple[bool, int, int]:
        now = time.monotonic()
        cutoff = now - window_s
        with self._lock:
            if len(self._windows) >= _MAX_MEMORY_BUCKETS and key not in self._windows:
                stale_keys = [
                    k for k, dq in self._windows.items() if not dq or dq[-1] <= cutoff
                ]
                for k in stale_keys:
                    self._windows.pop(k, None)
            bucket = self._windows.get(key)
            if bucket is None:
                bucket = deque()
                self._windows[key] = bucket
            while bucket and bucket[0] <= cutoff:
                bucket.popleft()
            if len(bucket) >= limit:
                retry_after = max(1, int(math.ceil((bucket[0] + window_s) - now)))
                return False, 0, retry_after
            bucket.append(now)
            remaining = max(0, limit - len(bucket))
            return True, remaining, 0

    def sliding_window_allow(
        self,
        key: str,
        *,
        limit: int,
        window_s: int = 60,
    ) -> tuple[bool, int, int]:
        """滑动窗口限流检查，返回 ``(allowed, remaining, retry_after_s)``。"""
        if limit <= 0:
            return True, 0, 0
        win = max(1, int(window_s))
        if self._client is None:
            return self._memory_sliding_window_allow(key, limit=limit, window_s=win)

        now = time.time()
        cutoff = now - win
        redis_key = f"ap:rl:{key}"
        member = f"{now:.6f}:{uuid.uuid4().hex}"
        try:
            pipe = self._client.pipeline()
            pipe.zremrangebyscore(redis_key, "-inf", cutoff)
            pipe.zadd(redis_key, {member: now})
            pipe.zcard(redis_key)
            pipe.expire(redis_key, win + 1)
            results = pipe.execute()
            count = int(results[2])
        except self._redis_errors as exc:
            log.warning("Redis sliding_window_allow failed; falling back to memory: %s", exc)
            return self._memory_sliding_window_allow(key, limit=limit, window_s=win)

        if count <= limit:
            return True, max(0, limit - count), 0

        retry_after = win
        try:
            zrem = getattr(self._client, "zrem", None)
            if callable(zrem):
                zrem(redis_key, member)
            zrange = getattr(self._client, "zrange", None)
            if callable(zrange):
                oldest = zrange(redis_key, 0, 0, withscores=True)
                if isinstance(oldest, (list, tuple)) and oldest:
                    first = oldest[0]
                    if isinstance(first, (list, tuple)) and len(first) >= 2:
                        oldest_ts = float(first[1])
                        retry_after = max(1, int(math.ceil((oldest_ts + win) - now)))
        except (*self._redis_errors, AttributeError):
            retry_after = win
        return False, 0, retry_after

    def publish_json(self, channel: str, payload: dict[str, Any]) -> bool:
        """向 Redis Pub/Sub 频道发布 JSON；未启用 Redis 时为空操作并返回 False。"""
        if self._client is None or not channel:
            return False
        try:
            encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
            self._client.publish(channel, encoded)
            return True
        except self._redis_errors as exc:
            log.debug("Redis publish_json failed on channel=%s: %s", channel, exc)
            return False


_backplane_lock = threading.Lock()
_backplane: RedisBackplane | None = None


def get_backplane() -> RedisBackplane:
    global _backplane
    with _backplane_lock:
        if _backplane is None:
            _backplane = RedisBackplane()
        return _backplane


def reset_backplane(instance: RedisBackplane | None = None) -> None:
    global _backplane
    with _backplane_lock:
        _backplane = instance
