"""Intent / Vision / Webhook 配置：环境变量 + 默认兜底。"""

from __future__ import annotations

import os

from .provider_profile import (
    DEFAULT_DEEPSEEK_VISION_MODEL,
    detect_provider,
    model_accepts_images,
    normalize_reasoning_effort,
    normalize_verbosity,
)


def _env(name: str, default: str = "") -> str:
    return (os.environ.get(name) or default).strip()


def _truthy(raw: str) -> bool:
    return raw.strip().lower() in ("1", "true", "yes", "on")


# ---- Vision ----

DEFAULT_VISION_ENABLED = "0"
DEFAULT_VISION_BASE_URL = "https://api.openai.com/v1"
DEFAULT_VISION_MODEL = "gpt-5.4-mini"
DEFAULT_VISION_TIMEOUT_SEC = "45"
DEFAULT_VISION_REASONING_EFFORT = "none"
DEFAULT_VISION_TEMPERATURE = "0.1"
DEFAULT_VISION_VERBOSITY = "none"
# always | fallback（启发式全失败后再调）| empty（仅无启发式候选时）
DEFAULT_VISION_WHEN = "fallback"
DEFAULT_VISION_SCREENSHOT = "1"
DEFAULT_VISION_DOM = "1"
DEFAULT_VISION_DOM_MODE = "compact"  # compact | full | off
DEFAULT_VISION_DOM_MAX = "50"
DEFAULT_VISION_IMAGE_MAX_KB = "220"
DEFAULT_VISION_IMAGE_SHORT_SIDE = "560"
DEFAULT_VISION_IMAGE_DETAIL = "low"  # low | auto | high | original；无 DOM 时自动升 auto，enhanced 升 high
DEFAULT_VISION_IMAGE_FORMAT = "webp"  # webp | jpeg | auto
# auto：按厂商能力决定是否传图；off：永不传图；force：强制传 image_url（真多模态网关）
DEFAULT_VISION_IMAGE_MODE = "auto"
# 单用例 vision 调用硬顶：0=不限（不建议）
DEFAULT_VISION_MAX_CALLS_PER_CASE = "30"


def intent_vision_enabled() -> bool:
    """Intent 自愈 / 编写 Vision 兜底总开关（默认关）。

    仅 IDE 侧 AI 辅助自动化（Intent 定位、采页 Vision 兜底）需要显式
    ``AUTOPILOT_INTENT_VISION=1``。Platform 设计域/codegen、纯 Chat 不传图
    均不读此开关；有 Key 不会自动开启。
    """
    return _truthy(_env("AUTOPILOT_INTENT_VISION", DEFAULT_VISION_ENABLED))


def vision_max_calls_per_case() -> int:
    """每用例最多调用多少次 vision；0=关闭上限。"""
    raw = _env("AUTOPILOT_VISION_MAX_CALLS_PER_CASE", DEFAULT_VISION_MAX_CALLS_PER_CASE)
    try:
        return max(0, int(raw or DEFAULT_VISION_MAX_CALLS_PER_CASE))
    except ValueError:
        return int(DEFAULT_VISION_MAX_CALLS_PER_CASE)


_VISION_KEY_ENVS = (
    "AUTOPILOT_VISION_API_KEY",
    "AP_AI_API_KEY",
    "ANTHROPIC_API_KEY",
    "OPENAI_API_KEY",
    "DEEPSEEK_API_KEY",
    "GEMINI_API_KEY",
    "GOOGLE_API_KEY",
    "DASHSCOPE_API_KEY",
    "QWEN_API_KEY",
)

_PROVIDER_KEY_ENVS: dict[str, tuple[str, ...]] = {
    "anthropic": ("ANTHROPIC_API_KEY",),
    "openai": ("OPENAI_API_KEY",),
    "deepseek": ("DEEPSEEK_API_KEY",),
    "gemini": ("GEMINI_API_KEY", "GOOGLE_API_KEY"),
    "qwen": ("DASHSCOPE_API_KEY", "QWEN_API_KEY"),
}


def ai_provider_env() -> str:
    return (_env("AUTOPILOT_VISION_PROVIDER") or _env("AP_AI_PROVIDER")).strip().lower()


def vision_local_key_allowed() -> bool:
    """企业锁定 Platform URL 时默认禁止本机 Vision Key（AUD-P2-007）。

    与链路 3「企业 Key 只在 Platform」对齐；Runner 若由 IT 注入 Key 跑 Vision，
    须显式 ``AUTOPILOT_VISION_ALLOW_LOCAL_KEY=1``。开发机未锁定 URL 时不受影响。
    """
    raw = _env("AUTOPILOT_VISION_ALLOW_LOCAL_KEY")
    if raw:
        return _truthy(raw)
    try:
        from ..runtime.platform_deploy import platform_url_locked  # 延迟：仅锁定部署 URL
    except ImportError:
        platform_url_locked = None  # Platform ``ap`` 切片可能无此模块
    if callable(platform_url_locked):
        try:
            if platform_url_locked():
                return False
            return True
        except (OSError, RuntimeError):
            return True

    # 无 platform_deploy：回落认环境变量部署
    if _env("AUTOPILOT_PLATFORM_URL"):
        ov = _env("AUTOPILOT_ALLOW_PLATFORM_URL_OVERRIDE").lower()
        if ov not in ("1", "true", "yes", "on"):
            return False
    return True


def vision_api_key_configured() -> bool:
    """环境中是否出现任一 Vision/厂商 Key（忽略企业锁定策略）。"""
    return any(_env(name) for name in _VISION_KEY_ENVS)


_PROVIDER_DEFAULT_BASE_URLS: dict[str, str] = {
    "anthropic": "https://api.anthropic.com",
    "openai": DEFAULT_VISION_BASE_URL,
    "qwen": "https://dashscope.aliyuncs.com/compatible-mode/v1",
    "gemini": "https://generativelanguage.googleapis.com/v1beta/openai",
    "deepseek": "https://api.deepseek.com",
}

_PROVIDER_DEFAULT_MODELS: dict[str, str] = {
    "anthropic": "claude-sonnet-5-5",
    "openai": DEFAULT_VISION_MODEL,
    "deepseek": "deepseek-chat",
    "qwen": "qwen-plus",
    "gemini": "gemini-2.5-flash",
}


def provider_key_envs(provider: str) -> tuple[str, ...]:
    return _PROVIDER_KEY_ENVS.get((provider or "").strip().lower(), ())


def provider_default_model(provider: str) -> str:
    return _PROVIDER_DEFAULT_MODELS.get(
        (provider or "").strip().lower(), DEFAULT_VISION_MODEL
    )


def provider_base_url(provider: str) -> str:
    prov = (provider or "").strip().lower()
    if prov == "anthropic":
        return (
            _env("ANTHROPIC_BASE_URL") or _PROVIDER_DEFAULT_BASE_URLS["anthropic"]
        ).rstrip("/")
    if prov == "openai":
        return (
            _env("OPENAI_BASE_URL") or _PROVIDER_DEFAULT_BASE_URLS["openai"]
        ).rstrip("/")
    if prov == "qwen":
        return (
            _env("QWEN_BASE_URL")
            or _env("DASHSCOPE_BASE_URL")
            or _PROVIDER_DEFAULT_BASE_URLS["qwen"]
        ).rstrip("/")
    if prov == "gemini":
        return (
            _env("GEMINI_BASE_URL") or _PROVIDER_DEFAULT_BASE_URLS["gemini"]
        ).rstrip("/")
    if prov == "deepseek":
        return (
            _env("DEEPSEEK_BASE_URL") or _PROVIDER_DEFAULT_BASE_URLS["deepseek"]
        ).rstrip("/")
    return (_env("OPENAI_BASE_URL") or DEFAULT_VISION_BASE_URL).rstrip("/")


def _provider_from_url(url: str) -> str:
    u = (url or "").strip().lower()
    if not u:
        return ""
    if "anthropic" in u:
        return "anthropic"
    if "deepseek" in u:
        return "deepseek"
    if "dashscope" in u:
        return "qwen"
    if "generativelanguage.googleapis" in u:
        return "gemini"
    if "11434" in u:
        return "ollama"
    return "openai"


def _provider_from_model(model: str) -> str:
    m = (model or "").strip().lower()
    if not m:
        return ""
    if m.startswith("claude-"):
        return "anthropic"
    if m.startswith("deepseek"):
        return "deepseek"
    if m.startswith("qwen"):
        return "qwen"
    if m.startswith("gemini"):
        return "gemini"
    if m.startswith(("gpt-", "o1", "o3", "o4")):
        return "openai"
    return ""


def _explicit_model_provider() -> str:
    """从显式模型环境变量推断厂商（不读取默认兜底型号）。"""
    if ap_model := _env("AP_AI_MODEL"):
        return _provider_from_model(ap_model)
    for prov, env_names in (
        ("anthropic", ("ANTHROPIC_MODEL",)),
        ("openai", ("OPENAI_MODEL",)),
        ("qwen", ("QWEN_MODEL", "DASHSCOPE_MODEL")),
        ("gemini", ("GEMINI_MODEL",)),
        ("deepseek", ("DEEPSEEK_MODEL",)),
    ):
        for env_name in env_names:
            val = _env(env_name)
            if val:
                return _provider_from_model(val) or prov
    return ""


def resolve_provider(explicit_provider: str = "", model: str = "") -> str:
    """统一厂商解析优先级：显式 Provider > 显式 Base URL > 显式 Model > 可用 Key。"""
    exp = (explicit_provider or "").strip().lower()
    if exp:
        return exp

    direct_url = _env("AUTOPILOT_VISION_BASE_URL") or _env("AP_AI_BASE_URL")
    if direct_url:
        return _provider_from_url(direct_url)

    # 显式 OPENAI_BASE_URL（如自建/聚合网关）且未指定其他 AP_AI_PROVIDER 时，走 openai 网关
    if _env("OPENAI_BASE_URL"):
        return "openai"
    for prov, env_names in (
        ("anthropic", ("ANTHROPIC_BASE_URL",)),
        ("qwen", ("QWEN_BASE_URL", "DASHSCOPE_BASE_URL")),
        ("gemini", ("GEMINI_BASE_URL",)),
        ("deepseek", ("DEEPSEEK_BASE_URL",)),
    ):
        for env_name in env_names:
            if _env(env_name):
                return prov

    if model:
        mp = _provider_from_model(model)
        if mp:
            return mp

    mp = _explicit_model_provider()
    if mp:
        return mp

    if _env("OPENAI_API_KEY"):
        return "openai"
    if _env("ANTHROPIC_API_KEY"):
        return "anthropic"
    if _env("DEEPSEEK_API_KEY"):
        return "deepseek"
    if _env("DASHSCOPE_API_KEY") or _env("QWEN_API_KEY"):
        return "qwen"
    if _env("GEMINI_API_KEY") or _env("GOOGLE_API_KEY"):
        return "gemini"
    return "openai"


def custom_gateway_fallback_key(prov: str) -> str:
    """严格自定义网关 Key 回退：绝不把其他厂商的密钥发往第三方未知网关。

    仅当：
    1. 未配置 AP_AI_BASE_URL / AUTOPILOT_VISION_BASE_URL，
    2. AP_AI_PROVIDER 为自定义 OpenAI 兼容厂商名（如 openrouter，不在内置表内），
    3. 且显式配置了非 api.openai.com 的 OPENAI_BASE_URL 时，
    才回退使用 OPENAI_API_KEY。
    其余所有自定义网关须使用 AP_AI_API_KEY / AUTOPILOT_VISION_API_KEY 或显式指定厂商的密钥。
    """
    if _env("AUTOPILOT_VISION_BASE_URL") or _env("AP_AI_BASE_URL"):
        return ""
    openai_url = _env("OPENAI_BASE_URL")
    if (
        prov not in _PROVIDER_KEY_ENVS
        and openai_url
        and "api.openai.com" not in openai_url.lower()
    ):
        return _env("OPENAI_API_KEY")
    return ""


def vision_api_key() -> str:
    if not vision_local_key_allowed():
        return ""
    for direct in ("AUTOPILOT_VISION_API_KEY", "AP_AI_API_KEY"):
        val = _env(direct)
        if val:
            return val
    prov = resolve_provider(ai_provider_env())
    for pkey in _PROVIDER_KEY_ENVS.get(prov, ()):
        val = _env(pkey)
        if val:
            return val
    return custom_gateway_fallback_key(prov)


def vision_base_url() -> str:
    explicit = _env("AUTOPILOT_VISION_BASE_URL") or _env("AP_AI_BASE_URL")
    if explicit:
        return explicit.rstrip("/")
    prov = resolve_provider(ai_provider_env())
    return provider_base_url(prov)


def chat_model() -> str:
    """编写/规划/文本定位 LLM 型号（纯文本；不做 DeepSeek vision 回落）。"""
    if _env("AP_AI_MODEL"):
        return _env("AP_AI_MODEL")
    prov = ai_provider_env()
    if prov:
        if prov == "anthropic":
            return _env("ANTHROPIC_MODEL") or _PROVIDER_DEFAULT_MODELS["anthropic"]
        if prov == "openai":
            return _env("OPENAI_MODEL") or _PROVIDER_DEFAULT_MODELS["openai"]
        if prov == "qwen":
            return (
                _env("QWEN_MODEL")
                or _env("DASHSCOPE_MODEL")
                or _PROVIDER_DEFAULT_MODELS["qwen"]
            )
        if prov == "gemini":
            return _env("GEMINI_MODEL") or _PROVIDER_DEFAULT_MODELS["gemini"]
        if prov == "deepseek":
            return _env("DEEPSEEK_MODEL") or _PROVIDER_DEFAULT_MODELS["deepseek"]
    for model_env in (
        "ANTHROPIC_MODEL",
        "OPENAI_MODEL",
        "QWEN_MODEL",
        "DASHSCOPE_MODEL",
        "GEMINI_MODEL",
        "DEEPSEEK_MODEL",
    ):
        if val := _env(model_env):
            return val
    return provider_default_model(resolve_provider())


def _resolve_vision_model_for_images(mid: str, url: str) -> str:
    """Intent Vision 识图：DeepSeek 文本型号自动升到官方 vision 实验模型。"""
    model_id = (mid or "").strip() or DEFAULT_VISION_MODEL
    provider = detect_provider("", model_id, url)
    if model_accepts_images(provider, model_id, base_url=url):
        return model_id
    if provider == "deepseek" or model_id.lower().startswith("deepseek"):
        return DEFAULT_DEEPSEEK_VISION_MODEL
    return model_id


def vision_model() -> str:
    """Intent Vision 识图 API 型号。

    只读 ``AUTOPILOT_VISION_MODEL``（Vision 专用）或 Chat 默认型号；
    ``AP_AI_LOCATE_MODEL`` 仅影响文本 codegen，不参与 Vision。
    DeepSeek ``v4-flash`` / ``v4-pro`` 等文本型号一律自动升到 ``-vision-exp``。
    若只要 DOM 不传图，设 ``AUTOPILOT_VISION_IMAGE_MODE=off``。
    """
    mid = _env("AUTOPILOT_VISION_MODEL") or chat_model()
    return _resolve_vision_model_for_images(mid, vision_base_url())


def vision_image_mode() -> str:
    """auto | off | force。"""
    raw = (_env("AUTOPILOT_VISION_IMAGE_MODE", DEFAULT_VISION_IMAGE_MODE) or "auto").lower()
    if raw in ("off", "none", "0", "false", "text", "text_only"):
        return "off"
    if raw in ("force", "always", "on", "1", "true"):
        return "force"
    return "auto"


def vision_reasoning_effort() -> str:
    """Vision 调用推理档位；默认 none（定位任务低延迟）。"""

    raw = (
        _env("AUTOPILOT_VISION_REASONING_EFFORT")
        or _env("AP_AI_REASONING_EFFORT")
        or DEFAULT_VISION_REASONING_EFFORT
    )
    return normalize_reasoning_effort(raw, default="none")


def vision_temperature() -> float:
    """Vision temperature；gpt-5 / Gemini3 / DeepSeek thinking 时仍可能省略。"""
    raw = (
        _env("AUTOPILOT_VISION_TEMPERATURE")
        or _env("AP_AI_TEMPERATURE")
        or DEFAULT_VISION_TEMPERATURE
    )
    try:
        return max(0.0, min(2.0, float(raw)))
    except ValueError:
        return 0.1


def vision_verbosity() -> str:
    """OpenAI gpt-5 verbosity；默认 none=不传。可回退 AP_AI_VERBOSITY。"""

    raw = (
        _env("AUTOPILOT_VISION_VERBOSITY")
        or _env("AP_AI_VERBOSITY")
        or DEFAULT_VISION_VERBOSITY
    )
    return normalize_verbosity(raw, default="none")


def vision_provider_is_text_only(
    base_url: str | None = None,
    model: str | None = None,
) -> bool:
    """当前 Vision 配置是否不应传图（DeepSeek 非 vision / 非 VL 千问等）。"""

    url = (base_url if base_url is not None else vision_base_url()).strip()
    mid = (model if model is not None else vision_model()).strip()
    provider = detect_provider("", mid, url)
    return not model_accepts_images(provider, mid, base_url=url)


def vision_accepts_images(
    base_url: str | None = None,
    model: str | None = None,
) -> bool:
    """当前配置是否应在请求里附带截图（image_url）。"""
    mode = vision_image_mode()
    if mode == "off":
        return False
    if mode == "force":
        # force 只允许绕过 auto/off 策略，不能伪造模型能力。DeepSeek 文本型号
        # 若误发图会浪费一次失败请求再降级，故仍 fail-closed 为 DOM-only。
        return not vision_provider_is_text_only(base_url, model)
    return not vision_provider_is_text_only(base_url, model)


def vision_timeout_sec() -> float:
    raw = _env("AUTOPILOT_VISION_TIMEOUT_SEC", DEFAULT_VISION_TIMEOUT_SEC)
    try:
        return max(10.0, float(raw or DEFAULT_VISION_TIMEOUT_SEC))
    except ValueError:
        return float(DEFAULT_VISION_TIMEOUT_SEC)


def vision_when() -> str:
    """always | fallback | empty。"""
    raw = (_env("AUTOPILOT_VISION_WHEN", DEFAULT_VISION_WHEN) or DEFAULT_VISION_WHEN).lower()
    if raw in ("always", "every", "all"):
        return "always"
    if raw in ("empty", "heuristic_empty", "no_heuristic"):
        return "empty"
    return "fallback"


def vision_screenshot_enabled() -> bool:
    return _truthy(_env("AUTOPILOT_VISION_SCREENSHOT", DEFAULT_VISION_SCREENSHOT))


def vision_dom_enabled() -> bool:
    mode = vision_dom_mode()
    if mode == "off":
        return False
    return _truthy(_env("AUTOPILOT_VISION_DOM", DEFAULT_VISION_DOM))


def vision_dom_mode() -> str:
    raw = (_env("AUTOPILOT_VISION_DOM_MODE", DEFAULT_VISION_DOM_MODE) or "compact").lower()
    if raw in ("full", "attrs", "rich"):
        return "full"
    if raw in ("off", "none", "0", "false"):
        return "off"
    return "compact"


def vision_dom_max() -> int:
    raw = _env("AUTOPILOT_VISION_DOM_MAX", DEFAULT_VISION_DOM_MAX)
    try:
        return max(1, min(200, int(raw or DEFAULT_VISION_DOM_MAX)))
    except ValueError:
        return int(DEFAULT_VISION_DOM_MAX)


def vision_image_max_kb() -> int:
    raw = _env("AUTOPILOT_VISION_IMAGE_MAX_KB", DEFAULT_VISION_IMAGE_MAX_KB)
    try:
        return max(32, min(2048, int(raw or DEFAULT_VISION_IMAGE_MAX_KB)))
    except ValueError:
        return int(DEFAULT_VISION_IMAGE_MAX_KB)


def vision_image_short_side() -> int:
    raw = _env("AUTOPILOT_VISION_IMAGE_SHORT_SIDE", DEFAULT_VISION_IMAGE_SHORT_SIDE)
    try:
        return max(160, min(1600, int(raw or DEFAULT_VISION_IMAGE_SHORT_SIDE)))
    except ValueError:
        return int(DEFAULT_VISION_IMAGE_SHORT_SIDE)


def vision_image_detail() -> str:
    raw = (_env("AUTOPILOT_VISION_IMAGE_DETAIL", DEFAULT_VISION_IMAGE_DETAIL) or "low").lower()
    if raw in ("high", "auto", "low", "original"):
        return raw
    return "low"


def vision_image_format() -> str:
    """截图压缩输出格式：webp | jpeg | auto（默认 webp）。"""
    raw = (_env("AUTOPILOT_VISION_IMAGE_FORMAT", DEFAULT_VISION_IMAGE_FORMAT) or "webp").lower()
    if raw in ("jpeg", "jpg"):
        return "jpeg"
    if raw == "auto":
        return "auto"
    return "webp"


def vision_image_enhanced() -> bool:
    """强制使用高清档（短边 720 / detail=high / DOM full）。"""
    return _truthy(_env("AUTOPILOT_VISION_IMAGE_ENHANCED", "0"))


# ---- IDE webhook receiver ----

DEFAULT_WEBHOOK_HOST = "127.0.0.1"
DEFAULT_WEBHOOK_PORT = "8765"
DEFAULT_IMPORT_SUBDIR = "imported_logical"


def intent_webhook_host() -> str:
    return _env("AUTOPILOT_INTENT_WEBHOOK_HOST", DEFAULT_WEBHOOK_HOST) or DEFAULT_WEBHOOK_HOST


def intent_webhook_port() -> int:
    raw = _env("AUTOPILOT_INTENT_WEBHOOK_PORT", DEFAULT_WEBHOOK_PORT)
    try:
        return max(1, int(raw or DEFAULT_WEBHOOK_PORT))
    except ValueError:
        return int(DEFAULT_WEBHOOK_PORT)


def intent_webhook_secret() -> str:
    return (
        _env("AUTOPILOT_WEBHOOK_SECRET")
        or _env("MC_WEBHOOK_SECRET")
        or ""
    )


def intent_import_subdir() -> str:
    return _env("AUTOPILOT_INTENT_IMPORT_SUBDIR", DEFAULT_IMPORT_SUBDIR) or DEFAULT_IMPORT_SUBDIR


def intent_watch_interval_sec() -> int:
    raw = _env("AUTOPILOT_INTENT_WATCH_INTERVAL_SEC", "30")
    try:
        return max(5, int(raw or "30"))
    except ValueError:
        return 30


def intent_auto_approve_min_quality() -> float:
    raw = _env("AUTOPILOT_INTENT_MIN_QUALITY", "0.8")
    try:
        return max(0.0, min(1.0, float(raw or "0.8")))
    except ValueError:
        return 0.8


# ---- 自愈预算 ----

DEFAULT_HEAL_BUDGET_MS = "3000"
DEFAULT_HEAL_CANDIDATE_TIMEOUT_MS = "1500"


def heal_budget_ms() -> int:
    """单步自愈总预算（毫秒）；超时后停止换候选。"""
    raw = _env("AUTOPILOT_INTENT_HEAL_BUDGET_MS", DEFAULT_HEAL_BUDGET_MS)
    try:
        return max(500, min(60_000, int(raw or DEFAULT_HEAL_BUDGET_MS)))
    except ValueError:
        return int(DEFAULT_HEAL_BUDGET_MS)


def heal_candidate_timeout_ms() -> int:
    """自愈阶段覆盖关键字 locator 查找超时（毫秒）。"""
    raw = _env("AUTOPILOT_INTENT_HEAL_CANDIDATE_TIMEOUT_MS", DEFAULT_HEAL_CANDIDATE_TIMEOUT_MS)
    try:
        return max(200, min(15_000, int(raw or DEFAULT_HEAL_CANDIDATE_TIMEOUT_MS)))
    except ValueError:
        return int(DEFAULT_HEAL_CANDIDATE_TIMEOUT_MS)
