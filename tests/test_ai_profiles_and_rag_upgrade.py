"""Tests for RAG built-in reranker, semantic test-point filtering, source_refs, and embedder_degraded."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from autopilot_platform.platform.ai import ai_case_generator
from autopilot_platform.platform.core.db import Base
from autopilot_platform.platform.design.design_models import TestPointRow as _TestPointRow
from autopilot_platform.platform.rag.reranker import builtin_lexical_rerank, tokenize_text
from autopilot_platform.platform.rag.vector_index_sqlite import resolve_rerank_fn
from autopilot_platform.platform.services.design.cases import generation as case_generation


def _dummy_custom_reranker(_query: str, hits: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return list(reversed(hits))


def test_builtin_lexical_rerank_boosts_title_and_phrase_matches() -> None:
    hits = [
        {
            "id": "noisy",
            "score": 0.78,
            "title": "系统通用配置说明",
            "content": "介绍基础参数与日志目录",
            "category": "general",
        },
        {
            "id": "exact",
            "score": 0.65,
            "title": "支付退款超时处理",
            "content": "订单支付退款超时后自动原路退回",
            "category": "pay",
        },
    ]

    reranked = builtin_lexical_rerank("支付退款超时", hits)
    assert len(reranked) == 2
    assert reranked[0]["id"] == "exact"
    assert reranked[0]["rerank_score"] > reranked[1]["rerank_score"]
    assert "rerank_score" in reranked[1]


def test_tokenize_text_handles_cjk_and_alnum() -> None:
    toks = tokenize_text("OAuth2 登录校验")
    assert "oauth2" in toks
    assert "登录" in toks
    assert "录校" in toks
    assert "校验" in toks


def test_resolve_rerank_fn_modes(monkeypatch: pytest.MonkeyPatch) -> None:
    # Default / unset -> builtin_lexical_rerank
    monkeypatch.delenv("AP_RAG_RERANKER", raising=False)
    assert resolve_rerank_fn() is builtin_lexical_rerank

    # Explicit builtin
    monkeypatch.setenv("AP_RAG_RERANKER", "builtin")
    assert resolve_rerank_fn() is builtin_lexical_rerank

    # Explicitly disabled
    for off_val in ("none", "off", "0"):
        monkeypatch.setenv("AP_RAG_RERANKER", off_val)
        assert resolve_rerank_fn() is None

    # External module:callable
    monkeypatch.setenv(
        "AP_RAG_RERANKER",
        f"{__name__}:_dummy_custom_reranker",
    )
    assert resolve_rerank_fn() is _dummy_custom_reranker

    # Explicit callable argument takes precedence over env
    monkeypatch.setenv("AP_RAG_RERANKER", "none")
    assert resolve_rerank_fn(_dummy_custom_reranker) is _dummy_custom_reranker


def test_test_points_context_ranks_relevant_above_newer_unrelated() -> None:
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    SessionLocal = sessionmaker(bind=engine)

    base_time = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)
    with SessionLocal() as db:
        # Older relevant test point
        db.add(
            _TestPointRow(
                id="tp-pay",
                project_id="proj-1",
                title="订单支付退款异常校验",
                description="检查余额不足及渠道退款超时重试机制",
                created_at=base_time,
            )
        )
        # Many newer unrelated test points
        for i in range(1, 26):
            db.add(
                _TestPointRow(
                    id=f"tp-unrelated-{i}",
                    project_id="proj-1",
                    title=f"用户头像上传规格校验{i}",
                    description=f"校验PNG和JPEG图片尺寸上限{i}",
                    created_at=base_time + timedelta(minutes=i),
                )
            )
        db.commit()

        # Without query: returns newest unrelated ones, missing older tp-pay when limit=5
        ctx_no_query = case_generation._test_points_context(db, "proj-1", limit=5)
        assert "订单支付退款异常校验" not in ctx_no_query

        # With relevant query: ranks tp-pay first even though 25 unrelated points are newer
        ctx_with_query = case_generation._test_points_context(
            db,
            "proj-1",
            query="用户发起订单支付退款超时后应原路退回",
            limit=5,
        )
        assert "订单支付退款异常校验" in ctx_with_query
        lines = [ln for ln in ctx_with_query.splitlines() if ln.startswith("- ")]
        assert lines[0].startswith("- 订单支付退款异常校验")

        # Fallback to recent when query has zero overlap
        ctx_fallback = case_generation._test_points_context(
            db,
            "proj-1",
            query="zzzz_completely_unrelated_xyz",
            limit=3,
        )
        assert "用户头像上传规格校验25" in ctx_fallback


def test_ai_case_generator_parses_source_refs_and_preserves_compat() -> None:
    assert "source_refs" in ai_case_generator._CASE_PROMPT

    payload_with_refs = {
        "cases": [
            {
                "case_key": "TC-PAY-001",
                "module": "支付",
                "title": "订单退款原路退回",
                "preconditions": ["已支付订单"],
                "logical_steps": ["进入订单详情", "点击申请退款"],
                "intent_steps": [
                    {"id": "s1", "action": "click", "target": "申请退款", "text": "点击申请退款"}
                ],
                "expected_results": ["退款成功并原路返回"],
                "priority": "P1",
                "source_refs": ["REQ-PAY-01", "知识库:支付退款规则", "TP-REFUND-01"],
            }
        ]
    }
    drafts = ai_case_generator._parse_cases_payload(payload_with_refs, module="支付")
    assert len(drafts) == 1
    assert drafts[0].generation_metadata["source_refs"] == [
        "REQ-PAY-01",
        "知识库:支付退款规则",
        "TP-REFUND-01",
    ]

    # Backward compatibility when source_refs is omitted
    payload_without_refs = {
        "cases": [
            {
                "title": "无引用字段的旧格式用例",
                "logical_steps": ["打开登录页"],
                "expected_results": ["页面正常展示"],
            }
        ]
    }
    drafts_legacy = ai_case_generator._parse_cases_payload(payload_without_refs, module="登录")
    assert len(drafts_legacy) == 1
    assert "source_refs" not in drafts_legacy[0].generation_metadata
