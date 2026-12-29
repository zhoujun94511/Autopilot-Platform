"""按配置选择嵌入器：本地 hashing / 远程 OpenAI 兼容 / auto。"""

from __future__ import annotations

import logging
import os

from ..ai import ai_config
from .hashing_embedder_adapter import HashingEmbedder
from .openai_embedder import OpenAIEmbedder

logger = logging.getLogger(__name__)


def rag_embedder_mode() -> str:
    """auto | hashing | openai

    - hashing：本地离线（无外网、无 Key）
    - openai：远程 Embedding API（``AP_AI_BASE_URL`` + Key + embedding model）
    - auto：有可用远程配置则 openai，否则 hashing
    """
    return ai_config.rag_embedder()


def _cfg_or_env(key: str) -> str:
    try:
        from ..ops.runtime_config import cfg_str

        val = cfg_str(key, "")
        if val:
            return val
    except (ImportError, AttributeError, TypeError, ValueError, RuntimeError):
        pass
    return (os.environ.get(key) or "").strip()


def get_embedder():
    mode = rag_embedder_mode()
    if mode == "hashing":
        return HashingEmbedder()
    dedicated_emb_url = _cfg_or_env("AP_EMBEDDING_BASE_URL")
    openai_key = _cfg_or_env("OPENAI_API_KEY")
    openai_base_url = _cfg_or_env("OPENAI_BASE_URL")
    provider = ai_config.ai_provider()
    if mode == "openai":
        if dedicated_emb_url:
            return OpenAIEmbedder(
                base_url=dedicated_emb_url,
                api_key=openai_key or ai_config.ai_api_key(),
            )
        if provider == "anthropic":
            if openai_key:
                return OpenAIEmbedder(
                    base_url=(
                        openai_base_url
                        or ai_config.provider_default_base_url("openai")
                    ),
                    api_key=openai_key,
                )
            return HashingEmbedder()
        return OpenAIEmbedder()
    # auto：优先远程，不可用或当前厂商不支持 /embeddings 时回退本地
    if provider == "anthropic":
        if dedicated_emb_url and (openai_key or ai_config.ai_api_key()):
            return OpenAIEmbedder(
                base_url=dedicated_emb_url,
                api_key=openai_key or ai_config.ai_api_key(),
            )
        if openai_key:
            return OpenAIEmbedder(
                base_url=(
                    openai_base_url
                    or ai_config.provider_default_base_url("openai")
                ),
                api_key=openai_key,
            )
        return HashingEmbedder()
    if provider == "deepseek" and not dedicated_emb_url:
        return HashingEmbedder()
    if ai_config.ai_api_key():
        try:
            emb = (
                OpenAIEmbedder(base_url=dedicated_emb_url)
                if dedicated_emb_url
                else OpenAIEmbedder()
            )
            if emb.api_key and emb.base_url and ai_config.ai_embedding_model():
                return emb
        except Exception as exc:  # noqa: BLE001
            logger.debug("openai embedder unavailable, fallback hashing: %s", exc)
    return HashingEmbedder()
