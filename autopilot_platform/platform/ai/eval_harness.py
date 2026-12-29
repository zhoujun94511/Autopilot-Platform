"""离线 AI 评测套件：RAG Recall@K / MRR 与用例生成质量评测。"""

from __future__ import annotations

from typing import Any, Callable, Sequence

from ..artifacts.quality_check import assess_logical_case


def _extract_hit_id(hit: Any) -> str:
    if isinstance(hit, str):
        return hit.strip()
    if isinstance(hit, dict):
        return str(hit.get("id") or hit.get("item_id") or "").strip()
    return str(getattr(hit, "id", "") or "").strip()


def evaluate_rag_recall(
    samples: Sequence[dict[str, Any]],
    retrieve_fn: Callable[[str, int], Sequence[Any]],
    *,
    top_k: int = 5,
) -> dict[str, Any]:
    """评测 RAG 检索召回质量，计算 Recall@K、MRR 与逐样本明细。

    每条样本字典支持：
    - ``query``: 查询文本
    - ``expected_ids`` (或 ``relevant_ids``): 期望命中的知识项 ID 集合/列表
    """
    k = max(1, int(top_k))
    breakdown: list[dict[str, Any]] = []
    recall_sum = 0.0
    mrr_sum = 0.0

    for sample in samples:
        query = str(sample.get("query") or "")
        raw_expected = sample.get("expected_ids")
        if raw_expected is None:
            raw_expected = sample.get("relevant_ids") or []
        expected_list = [str(x).strip() for x in raw_expected if str(x).strip()]
        expected_set = set(expected_list)

        raw_hits = list(retrieve_fn(query, k))[:k]
        retrieved_ids = [hid for hid in (_extract_hit_id(h) for h in raw_hits) if hid]

        if expected_set:
            matched = expected_set & set(retrieved_ids)
            sample_recall = len(matched) / len(expected_set)
            rr = 0.0
            for rank, hid in enumerate(retrieved_ids, start=1):
                if hid in expected_set:
                    rr = 1.0 / rank
                    break
        else:
            matched = set()
            sample_recall = 1.0
            rr = 1.0

        recall_sum += sample_recall
        mrr_sum += rr
        breakdown.append(
            {
                "query": query,
                "expected_ids": expected_list,
                "retrieved_ids": retrieved_ids,
                "matched_ids": sorted(matched),
                "recall": round(sample_recall, 4),
                "reciprocal_rank": round(rr, 4),
                "hit": bool(matched) if expected_set else True,
            }
        )

    count = len(samples)
    return {
        "top_k": k,
        "sample_count": count,
        "recall_at_k": round(recall_sum / count, 4) if count else 0.0,
        "mrr": round(mrr_sum / count, 4) if count else 0.0,
        "samples": breakdown,
    }


def _normalize_generated_cases(raw: Any) -> list[dict[str, Any]]:
    if raw is None:
        return []
    if isinstance(raw, dict):
        if isinstance(raw.get("cases"), list):
            return [c for c in raw["cases"] if isinstance(c, dict)]
        return [raw]
    if isinstance(raw, Sequence) and not isinstance(raw, (str, bytes)):
        return [c for c in raw if isinstance(c, dict)]
    return []


def evaluate_case_generation(
    samples: Sequence[dict[str, Any]],
    generate_fn: Callable[[str], Any],
    *,
    min_score: float = 0.6,
) -> dict[str, Any]:
    """离线评测用例生成质量：调用 ``quality_check.assess_logical_case`` 统计通过率与均分。

    每条样本字典支持：
    - ``requirement`` (或 ``requirement_text`` / ``query``): 需求文本
    - ``id`` (可选): 样本标识
    """
    threshold = float(min_score)
    passed_count = 0
    score_sum = 0.0
    failures: list[dict[str, Any]] = []

    for idx, sample in enumerate(samples):
        sample_id = str(sample.get("id") or f"sample_{idx + 1}")
        req = str(
            sample.get("requirement")
            or sample.get("requirement_text")
            or sample.get("query")
            or ""
        )
        cases = _normalize_generated_cases(generate_fn(req))
        if not cases:
            failures.append(
                {
                    "sample_id": sample_id,
                    "requirement": req,
                    "score": 0.0,
                    "case_count": 0,
                    "issues": ["未生成任何有效用例"],
                }
            )
            continue

        case_scores: list[float] = []
        sample_issues: list[str] = []
        for case in cases:
            quality = assess_logical_case(
                title=str(case.get("title") or ""),
                logical_steps=[str(s) for s in (case.get("logical_steps") or [])],
                expected_results=[str(e) for e in (case.get("expected_results") or [])],
                requirement_text=req,
                intent_steps=case.get("intent_steps"),
            )
            case_scores.append(float(quality.get("score") or 0.0))
            for issue in quality.get("issues") or []:
                s_issue = str(issue)
                if s_issue not in sample_issues:
                    sample_issues.append(s_issue)

        avg_sample_score = sum(case_scores) / len(case_scores)
        score_sum += avg_sample_score
        if avg_sample_score >= threshold:
            passed_count += 1
        else:
            failures.append(
                {
                    "sample_id": sample_id,
                    "requirement": req,
                    "score": round(avg_sample_score, 4),
                    "case_count": len(cases),
                    "issues": sample_issues,
                }
            )

    count = len(samples)
    return {
        "min_score": threshold,
        "sample_count": count,
        "passed_count": passed_count,
        "pass_rate": round(passed_count / count, 4) if count else 0.0,
        "avg_quality_score": round(score_sum / count, 4) if count else 0.0,
        "failures": failures,
    }
