"""Unified 3-role AI model profiles (pure headless Python, zero PyQt6).

Roles:
- ``planner``: strong reasoning / test design / planning
- ``grounding``: visual / DOM grounding
- ``fast``: low-latency cleanup / classification

Resolution order per role:
1. Explicit per-role env vars:
   ``AP_AI_PROFILE_<ROLE>_PROVIDER``, ``AP_AI_PROFILE_<ROLE>_MODEL``,
   ``AP_AI_PROFILE_<ROLE>_BASE_URL``, ``AP_AI_PROFILE_<ROLE>_API_KEY``
2. JSON env var ``AP_AI_PROFILES`` mapping ``{role: {provider, model, base_url, api_key}}``
3. Backward-compatible fallback to ``autopilot.intent.config``
"""

from __future__ import annotations

from dataclasses import dataclass
import json
import os
from typing import Any

from . import config as intent_config
from .provider_profile import detect_provider, model_accepts_images

MODEL_ROLES: tuple[str, ...] = ("planner", "grounding", "fast")
_TOOL_CAPABLE_PROVIDERS: frozenset[str] = frozenset(
    {"openai", "anthropic", "deepseek", "qwen", "gemini"}
)


@dataclass(frozen=True)
class ModelProfile:
    role: str
    provider: str
    model: str
    base_url: str
    api_key: str
    supports_vision: bool
    supports_tools: bool
    source: str


def _env(name: str) -> str:
    return (os.environ.get(name) or "").strip()


def _load_json_profiles() -> dict[str, dict[str, Any]]:
    raw = _env("AP_AI_PROFILES")
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except (ValueError, TypeError):
        return {}
    if not isinstance(parsed, dict):
        return {}
    out: dict[str, dict[str, Any]] = {}
    for k, v in parsed.items():
        if isinstance(k, str) and isinstance(v, dict):
            out[k.strip().lower()] = v
    return out


def _provider_api_key(provider: str) -> str:
    if not intent_config.vision_local_key_allowed():
        return ""
    for env_name in intent_config.provider_key_envs(provider):
        val = _env(env_name)
        if val:
            return val
    for env_name in ("AP_AI_API_KEY", "AUTOPILOT_VISION_API_KEY"):
        val = _env(env_name)
        if val:
            return val
    return ""


def resolve_model_profile(role: str) -> ModelProfile:
    """Resolve the effective :class:`ModelProfile` for ``planner | grounding | fast``."""
    norm_role = (role or "").strip().lower()
    if norm_role not in MODEL_ROLES:
        raise ValueError(
            f"Unknown model profile role: {role!r}; expected one of {MODEL_ROLES}"
        )

    prefix = f"AP_AI_PROFILE_{norm_role.upper()}_"
    env_provider = _env(f"{prefix}PROVIDER").lower()
    env_model = _env(f"{prefix}MODEL")
    env_base_url = _env(f"{prefix}BASE_URL").rstrip("/")
    env_api_key = _env(f"{prefix}API_KEY")
    has_env_override = any((env_provider, env_model, env_base_url, env_api_key))

    json_entry = _load_json_profiles().get(norm_role, {})
    json_provider = str(json_entry.get("provider") or "").strip().lower()
    json_model = str(json_entry.get("model") or "").strip()
    json_base_url = str(json_entry.get("base_url") or "").strip().rstrip("/")
    json_api_key = str(json_entry.get("api_key") or "").strip()
    has_json_override = any((json_provider, json_model, json_base_url, json_api_key))

    exp_provider = env_provider or json_provider
    exp_model = env_model or json_model
    exp_base_url = env_base_url or json_base_url
    exp_api_key = env_api_key or json_api_key

    if has_env_override:
        source = "env"
    elif has_json_override:
        source = "json"
    else:
        source = "fallback"

    default_provider = intent_config.resolve_provider(intent_config.ai_provider_env())

    if exp_provider:
        provider = exp_provider
    elif exp_base_url or exp_model:
        provider = detect_provider("", exp_model, exp_base_url) or default_provider
    else:
        provider = default_provider

    if exp_base_url:
        base_url = exp_base_url
    elif exp_provider and exp_provider != default_provider:
        base_url = intent_config.provider_base_url(provider)
    else:
        base_url = intent_config.vision_base_url()

    if exp_model:
        model = exp_model
    elif exp_provider and exp_provider != default_provider:
        model = intent_config.provider_default_model(provider)
    elif norm_role == "grounding":
        model = intent_config.vision_model()
    else:
        model = intent_config.chat_model()

    if not intent_config.vision_local_key_allowed():
        api_key = ""
    elif exp_api_key:
        api_key = exp_api_key
    elif provider != default_provider:
        api_key = _provider_api_key(provider)
    else:
        api_key = intent_config.vision_api_key()

    detected = detect_provider(provider, model, base_url)

    if isinstance(json_entry.get("supports_vision"), bool) and not has_env_override:
        supports_vision = json_entry["supports_vision"]
    else:
        supports_vision = bool(
            model_accepts_images(detected, model, base_url=base_url)
            and (
                intent_config.vision_accepts_images(base_url=base_url, model=model)
                if source == "fallback" and norm_role == "grounding"
                else True
            )
        )

    if isinstance(json_entry.get("supports_tools"), bool) and not has_env_override:
        supports_tools = json_entry["supports_tools"]
    else:
        supports_tools = detected in _TOOL_CAPABLE_PROVIDERS

    return ModelProfile(
        role=norm_role,
        provider=provider,
        model=model,
        base_url=base_url,
        api_key=api_key,
        supports_vision=supports_vision,
        supports_tools=supports_tools,
        source=source,
    )


def list_model_profiles() -> dict[str, dict[str, Any]]:
    """Return a redacted summary of all 3 roles (never exposing raw API keys)."""
    result: dict[str, dict[str, Any]] = {}
    for role in MODEL_ROLES:
        prof = resolve_model_profile(role)
        result[role] = {
            "role": prof.role,
            "provider": prof.provider,
            "model": prof.model,
            "base_url": prof.base_url,
            "has_api_key": bool(prof.api_key),
            "supports_vision": prof.supports_vision,
            "supports_tools": prof.supports_tools,
            "source": prof.source,
        }
    return result
