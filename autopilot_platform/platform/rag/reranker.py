"""Zero-dependency deterministic lexical cross-reranker for RAG hits."""

from __future__ import annotations

import re
from typing import Any

_ALNUM_RE = re.compile(r"[a-z0-9_]+")
_CJK_RUN_RE = re.compile(
    r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\u3040-\u30ff\uac00-\ud7af]+"
)


def tokenize_text(text: str) -> set[str]:
    """Tokenize text into lowercase alphanumeric words and CJK bigrams."""
    low = (text or "").strip().lower()
    if not low:
        return set()
    tokens: set[str] = set(_ALNUM_RE.findall(low))
    for run in _CJK_RUN_RE.findall(low):
        if len(run) == 1:
            tokens.add(run)
        else:
            for idx in range(len(run) - 1):
                tokens.add(run[idx : idx + 2])
    return tokens


def builtin_lexical_rerank(
    query: str,
    hits: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Deterministic lexical cross-reranker blending base score with lexical signals.

    Blends ``0.65 * base_score + 0.35 * lexical_boost`` where ``lexical_boost``
    combines query token coverage, title match coverage, and exact phrase match.
    """
    if not hits:
        return []

    q_norm = (query or "").strip().lower()
    q_tokens = tokenize_text(q_norm)
    if not q_norm or not q_tokens:
        return [
            {**dict(h), "rerank_score": float(h.get("score") or 0.0)}
            for h in hits
        ]

    scored: list[tuple[float, float, dict[str, Any]]] = []
    q_len = float(len(q_tokens))
    for hit in hits:
        base_score = float(hit.get("score") or 0.0)
        title = str(hit.get("title") or "")
        content = str(hit.get("content") or "")
        category = str(hit.get("category") or "")

        title_low = title.lower()
        combined_low = f"{title}\n{content}\n{category}".lower()

        title_tokens = tokenize_text(title_low)
        all_tokens = tokenize_text(combined_low)

        coverage = len(q_tokens & all_tokens) / q_len
        title_cov = len(q_tokens & title_tokens) / q_len
        if q_norm in title_low:
            phrase_boost = 1.0
        elif q_norm in combined_low:
            phrase_boost = 0.6
        else:
            phrase_boost = 0.0

        lexical_boost = min(1.0, 0.45 * coverage + 0.35 * title_cov + 0.20 * phrase_boost)
        rerank_score = round(0.65 * base_score + 0.35 * lexical_boost, 6)

        enriched = dict(hit)
        enriched["rerank_score"] = rerank_score
        scored.append((rerank_score, base_score, enriched))

    scored.sort(key=lambda item: (item[0], item[1]), reverse=True)
    return [item[2] for item in scored]
