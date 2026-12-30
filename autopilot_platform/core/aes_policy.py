"""AES-256-GCM transport encryption policy store and path-pattern matching."""

from __future__ import annotations

import asyncio
import fnmatch
import json
import logging
import os
import threading
import time
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

logger = logging.getLogger(__name__)

AES_HEADER = "X-AP-Encrypted"
AES_ACCEPT_HEADER = "X-AP-Accept-Encrypted"
AES_KEY_ID_HEADER = "X-AP-Key-Id"
AES_ALGORITHM = "AES-256-GCM"
AES_VERSION = "aes-256-gcm-v1"
HKDF_INFO: bytes = b"autopilot-aes-transport-v1"

AES_POLICY_RUNTIME_CONFIG_KEY = "AP_AES_TRANSPORT_POLICY_JSON"
AES_POLICY_REDIS_KEY = "ap:aes:policy"
_REDIS_SYNC_INTERVAL_SEC = 5.0

_redis_client_lock = threading.Lock()
_redis_client_url: str = ""
_redis_client_instance: Any = None

SESSION_KEY_TTL_SECONDS = 7200
MAX_SESSION_KEYS = 4096
MAX_POLICY_ENTRIES = 100
MAX_ENCRYPTED_BODY_BYTES = 16 * 1024 * 1024

IMMUTABLE_WHITELIST_PATHS: tuple[str, ...] = (
    "/health",
    "/healthz",
    "/readyz",
    "/api/v1/security/handshake",
    "/api/v1/security/crypto-policy",
    "/api/v1/jobs/*/logs/stream",
    "/api/v1/device-remote-sessions/*/ws",
    "/api/v1/device-remote-sessions/*/logs/stream",
    "/api/v1/jobs/*/report",
    "/api/v1/jobs/*/report/junit.xml",
    "/api/v1/jobs/*/evidence/*",
    "/api/v1/artifacts/*/download",
    "/api/v1/app-builds/*/download",
)

MANDATORY_ENCRYPTED_PATHS: tuple[str, ...] = (
    "/api/v1/auth/login",
    "/api/v1/auth/refresh",
    "/api/v1/auth/users",
    "/api/v1/auth/users/*",
    "/api/v1/invites/*/register",
    "/api/v1/auth/ide-handoff/consume",
    "/api/v1/tokens",
)

DEFAULT_ENCRYPTED_PATHS: tuple[str, ...] = MANDATORY_ENCRYPTED_PATHS + (
    "/api/v1/ops/config",
    "/api/v1/ops/config/*",
    "/api/v1/webhooks",
    "/api/v1/webhooks/*",
)

_TRUE_VALUES = frozenset({"1", "true", "yes", "on"})


def _env_bool(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in _TRUE_VALUES


def _normalize_path(path: str) -> str:
    cleaned = (path or "/").strip()
    if not cleaned:
        return "/"
    if cleaned != "/":
        cleaned = cleaned.rstrip("/")
    return cleaned or "/"


def parse_path_list(raw: str | Sequence[str]) -> list[str]:
    """Normalize and deduplicate a comma-separated string or sequence of path patterns."""
    items = raw.split(",") if isinstance(raw, str) else list(raw)
    result: list[str] = []
    seen: set[str] = set()
    for entry in items:
        s = str(entry).strip()
        if not s:
            continue
        if s != "/" and not s.endswith("/*"):
            s = s.rstrip("/")
        if s not in seen:
            seen.add(s)
            result.append(s)
    return result


def matches_any_pattern(path: str, patterns: Sequence[str]) -> bool:
    """Match an HTTP request path against fnmatch patterns (normalizing trailing slashes)."""
    norm_path = _normalize_path(path)
    for raw_pat in patterns:
        pat = (raw_pat or "").strip()
        if not pat:
            continue
        norm_pat = pat if pat == "/" or pat.endswith("/*") else pat.rstrip("/")
        if norm_path == norm_pat or fnmatch.fnmatchcase(norm_path, norm_pat):
            return True
    return False


def is_mandatory_encrypted_path(path: str) -> bool:
    """Return True if path matches any mandatory auth/token endpoint that can never be whitelisted."""
    return matches_any_pattern(path, MANDATORY_ENCRYPTED_PATHS)


def _whitelist_pattern_matches_mandatory(pattern: str) -> bool:
    """Return True if a whitelist pattern would match any mandatory encrypted path."""
    if matches_any_pattern(pattern, MANDATORY_ENCRYPTED_PATHS):
        return True
    for mandatory in MANDATORY_ENCRYPTED_PATHS:
        sample = mandatory.replace("*", "sample")
        if matches_any_pattern(sample, (pattern,)):
            return True
    return False


def is_whitelisted_path(path: str, policy: AesPolicySnapshot) -> bool:
    """Return True if path bypasses AES transport encryption under the current policy."""
    if not policy.enabled:
        return True
    if is_mandatory_encrypted_path(path):
        return False
    return matches_any_pattern(path, policy.whitelist_paths)


def should_encrypt_path(path: str, policy: AesPolicySnapshot) -> bool:
    """Determine whether a request path should use AES encryption under the current policy."""
    if not policy.enabled:
        return False
    if is_mandatory_encrypted_path(path):
        return True
    if matches_any_pattern(path, policy.whitelist_paths):
        return False
    return matches_any_pattern(path, policy.encrypted_paths)


@dataclass(frozen=True)
class AesPolicySnapshot:
    """Immutable snapshot of the active AES transport encryption policy."""

    enabled: bool
    enforce_required: bool
    whitelist_paths: tuple[str, ...]
    encrypted_paths: tuple[str, ...]

    def to_public_dict(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled,
            "algorithm": AES_ALGORITHM,
            "version": AES_VERSION,
            "enforce_required": self.enforce_required,
            "whitelist_paths": list(self.whitelist_paths),
            "encrypted_paths": list(self.encrypted_paths),
        }

    def to_admin_dict(self) -> dict[str, Any]:
        payload = self.to_public_dict()
        payload["immutable_whitelist_paths"] = list(IMMUTABLE_WHITELIST_PATHS)
        payload["mandatory_encrypted_paths"] = list(MANDATORY_ENCRYPTED_PATHS)
        return payload


def _merge_immutable_whitelist(paths: Sequence[str]) -> tuple[str, ...]:
    safe_paths = [
        p for p in parse_path_list(paths) if not _whitelist_pattern_matches_mandatory(p)
    ]
    merged = parse_path_list(list(IMMUTABLE_WHITELIST_PATHS) + safe_paths)
    return tuple(merged)


def _merge_mandatory_encrypted(paths: Sequence[str]) -> tuple[str, ...]:
    merged = parse_path_list(list(MANDATORY_ENCRYPTED_PATHS) + list(paths))
    return tuple(merged)


def _validate_policy_paths(paths: Sequence[str], label: str) -> list[str]:
    if len(paths) > MAX_POLICY_ENTRIES:
        raise ValueError(f"{label} 最多允许配置 {MAX_POLICY_ENTRIES} 条路径")
    cleaned = parse_path_list(paths)
    if len(cleaned) > MAX_POLICY_ENTRIES:
        raise ValueError(f"{label} 最多允许配置 {MAX_POLICY_ENTRIES} 条路径")
    for p in cleaned:
        if not p.startswith("/") or len(p) > 200 or any(ch.isspace() for ch in p):
            raise ValueError(
                f"{label} 包含非法路径模式: {p!r}（必须以 / 开头且不含空白字符）"
            )
    return cleaned


def _get_redis_url() -> str:
    return (
        os.environ.get("REDIS_URL", "").strip()
        or os.environ.get("MC_REDIS_URL", "").strip()
    )


def _get_redis_client() -> Any | None:
    """Return a lazily initialized Redis client when REDIS_URL is configured, else None."""
    global _redis_client_url, _redis_client_instance
    url = _get_redis_url()
    if not url:
        return None
    with _redis_client_lock:
        if _redis_client_instance is not None and _redis_client_url == url:
            return _redis_client_instance
        try:
            import redis  # type: ignore[import-not-found]
        except ImportError:
            logger.debug("redis package not installed; skipping Redis sync")
            return None
        try:
            client = redis.Redis.from_url(
                url,
                socket_connect_timeout=1.5,
                socket_timeout=1.5,
                decode_responses=False,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("failed to initialize Redis client for AES sync: %s", exc)
            return None
        _redis_client_url = url
        _redis_client_instance = client
        return client


def _serialize_policy(policy: AesPolicySnapshot) -> str:
    return json.dumps(
        {
            "enabled": policy.enabled,
            "enforce_required": policy.enforce_required,
            "whitelist_paths": list(policy.whitelist_paths),
            "encrypted_paths": list(policy.encrypted_paths),
        },
        separators=(",", ":"),
        ensure_ascii=False,
    )


def _deserialize_policy(raw: str | bytes | dict[str, Any]) -> AesPolicySnapshot | None:
    try:
        if isinstance(raw, bytes):
            data = json.loads(raw.decode("utf-8"))
        elif isinstance(raw, str):
            data = json.loads(raw)
        elif isinstance(raw, dict):
            data = raw
        else:
            return None
    except (UnicodeDecodeError, json.JSONDecodeError, TypeError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    raw_wl = data.get("whitelist_paths")
    raw_enc = data.get("encrypted_paths")
    wl_list = raw_wl if isinstance(raw_wl, list) else []
    enc_list = raw_enc if isinstance(raw_enc, list) else list(DEFAULT_ENCRYPTED_PATHS)
    try:
        validated_wl = _validate_policy_paths(
            [str(p) for p in wl_list if not _whitelist_pattern_matches_mandatory(str(p))],
            "whitelist_paths",
        )
        validated_enc = _validate_policy_paths([str(p) for p in enc_list], "encrypted_paths")
    except ValueError:
        return None
    return AesPolicySnapshot(
        enabled=bool(data.get("enabled", False)),
        enforce_required=bool(data.get("enforce_required", False)),
        whitelist_paths=_merge_immutable_whitelist(validated_wl),
        encrypted_paths=_merge_mandatory_encrypted(validated_enc),
    )


class AesPolicyStore:
    """Thread-safe runtime AES transport whitelist & enforcement policy store."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._persist_lock = threading.Lock()
        self._policy = self._build_from_env()
        self._loaded_persisted = False
        self._last_sync_ts = 0.0

    @staticmethod
    def _build_from_env() -> AesPolicySnapshot:
        enabled = _env_bool("AP_AES_TRANSPORT_ENABLED", default=False)
        enforce_required = _env_bool("AP_AES_TRANSPORT_ENFORCE_REQUIRED", default=False)
        raw_wl = os.environ.get("AP_AES_TRANSPORT_WHITELIST_PATHS", "")
        raw_enc = os.environ.get("AP_AES_TRANSPORT_ENCRYPTED_PATHS", "")
        wl = _merge_immutable_whitelist(parse_path_list(raw_wl))
        enc_source: Sequence[str] = (
            parse_path_list(raw_enc) if raw_enc.strip() else DEFAULT_ENCRYPTED_PATHS
        )
        enc = _merge_mandatory_encrypted(enc_source)
        return AesPolicySnapshot(
            enabled=enabled,
            enforce_required=enforce_required,
            whitelist_paths=wl,
            encrypted_paths=enc,
        )

    @staticmethod
    def _load_from_runtime_config() -> AesPolicySnapshot | None:
        try:
            from autopilot_platform.platform.ops import runtime_config
        except ImportError:
            return None
        try:
            raw = runtime_config.get_override(AES_POLICY_RUNTIME_CONFIG_KEY)
            if not raw:
                return None
            return _deserialize_policy(raw)
        except Exception as exc:  # noqa: BLE001
            logger.debug("AES policy runtime_config load skipped: %s", exc)
            return None

    @staticmethod
    def _save_to_runtime_config(policy: AesPolicySnapshot) -> None:
        try:
            from autopilot_platform.platform.ops import runtime_config
        except ImportError:
            return
        try:
            runtime_config.save_runtime_config(
                {AES_POLICY_RUNTIME_CONFIG_KEY: _serialize_policy(policy)},
                replace=False,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("AES policy runtime_config save failed: %s", exc)

    @staticmethod
    def _load_from_redis() -> AesPolicySnapshot | None:
        client = _get_redis_client()
        if client is None:
            return None
        try:
            raw = client.get(AES_POLICY_REDIS_KEY)
            if not raw:
                return None
            return _deserialize_policy(raw)
        except Exception as exc:  # noqa: BLE001
            logger.debug("AES policy Redis load failed: %s", exc)
            return None

    @staticmethod
    def _save_to_redis(policy: AesPolicySnapshot) -> None:
        client = _get_redis_client()
        if client is None:
            return
        try:
            client.set(AES_POLICY_REDIS_KEY, _serialize_policy(policy))
        except Exception as exc:  # noqa: BLE001
            logger.warning("AES policy Redis save failed: %s", exc)

    def get_policy(self) -> AesPolicySnapshot:
        need_initial_load = False
        need_redis_sync = False
        now = time.monotonic()
        with self._lock:
            if not self._loaded_persisted:
                need_initial_load = True
            elif _get_redis_url() and (now - self._last_sync_ts) >= _REDIS_SYNC_INTERVAL_SEC:
                need_redis_sync = True
                self._last_sync_ts = now

        if need_initial_load:
            loaded = self._load_from_redis() if _get_redis_url() else None
            if loaded is None:
                loaded = self._load_from_runtime_config()
            with self._lock:
                if not self._loaded_persisted:
                    if loaded is not None:
                        self._policy = loaded
                    self._loaded_persisted = True
                    self._last_sync_ts = time.monotonic()
        elif need_redis_sync:
            synced = self._load_from_redis()
            if synced is not None:
                with self._lock:
                    self._policy = synced

        with self._lock:
            return self._policy

    async def get_policy_async(self) -> AesPolicySnapshot:
        """Async-safe policy lookup that offloads initial/periodic Redis sync off the event loop."""
        need_initial_load = False
        need_redis_sync = False
        now = time.monotonic()
        with self._lock:
            if not self._loaded_persisted:
                need_initial_load = True
            elif _get_redis_url() and (now - self._last_sync_ts) >= _REDIS_SYNC_INTERVAL_SEC:
                need_redis_sync = True
                self._last_sync_ts = now
            else:
                return self._policy

        if need_initial_load:
            loaded = await asyncio.to_thread(self._load_from_redis) if _get_redis_url() else None
            if loaded is None:
                loaded = await asyncio.to_thread(self._load_from_runtime_config)
            with self._lock:
                if not self._loaded_persisted:
                    if loaded is not None:
                        self._policy = loaded
                    self._loaded_persisted = True
                    self._last_sync_ts = time.monotonic()
        elif need_redis_sync:
            synced = await asyncio.to_thread(self._load_from_redis)
            if synced is not None:
                with self._lock:
                    self._policy = synced

        with self._lock:
            return self._policy

    def update_policy(
        self,
        *,
        whitelist_paths: Sequence[str] | None = None,
        encrypted_paths: Sequence[str] | None = None,
        enforce_required: bool | None = None,
        enabled: bool | None = None,
    ) -> AesPolicySnapshot:
        with self._persist_lock:
            with self._lock:
                if whitelist_paths is not None:
                    validated_wl = _validate_policy_paths(whitelist_paths, "whitelist_paths")
                    for p in validated_wl:
                        if _whitelist_pattern_matches_mandatory(p):
                            raise ValueError(
                                f"whitelist_paths 禁止包含强制加密的认证接口路径: {p!r}"
                            )
                    next_wl = _merge_immutable_whitelist(validated_wl)
                else:
                    next_wl = self._policy.whitelist_paths

                if encrypted_paths is not None:
                    validated_enc = _validate_policy_paths(encrypted_paths, "encrypted_paths")
                    next_enc = _merge_mandatory_encrypted(validated_enc)
                else:
                    next_enc = self._policy.encrypted_paths

                new_policy = AesPolicySnapshot(
                    enabled=self._policy.enabled if enabled is None else bool(enabled),
                    enforce_required=(
                        self._policy.enforce_required
                        if enforce_required is None
                        else bool(enforce_required)
                    ),
                    whitelist_paths=next_wl,
                    encrypted_paths=next_enc,
                )
                self._policy = new_policy
                self._loaded_persisted = True
                self._last_sync_ts = time.monotonic()

            self._save_to_redis(new_policy)
            self._save_to_runtime_config(new_policy)
            return new_policy

    def reset_from_env(self) -> AesPolicySnapshot:
        with self._lock:
            self._policy = self._build_from_env()
            self._loaded_persisted = True
            self._last_sync_ts = time.monotonic()
            return self._policy


_POLICY_STORE = AesPolicyStore()


def get_aes_policy_store() -> AesPolicyStore:
    """Return the process-wide AES transport policy store singleton."""
    return _POLICY_STORE


__all__ = [
    "AES_ACCEPT_HEADER",
    "AES_ALGORITHM",
    "AES_HEADER",
    "AES_KEY_ID_HEADER",
    "AES_VERSION",
    "DEFAULT_ENCRYPTED_PATHS",
    "HKDF_INFO",
    "IMMUTABLE_WHITELIST_PATHS",
    "MANDATORY_ENCRYPTED_PATHS",
    "MAX_ENCRYPTED_BODY_BYTES",
    "MAX_POLICY_ENTRIES",
    "MAX_SESSION_KEYS",
    "SESSION_KEY_TTL_SECONDS",
    "AesPolicySnapshot",
    "AesPolicyStore",
    "_validate_policy_paths",
    "get_aes_policy_store",
    "is_mandatory_encrypted_path",
    "is_whitelisted_path",
    "matches_any_pattern",
    "parse_path_list",
    "should_encrypt_path",
]
