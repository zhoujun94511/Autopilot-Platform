"""RAG 编排：嵌入器工厂 + SQLite/FTS5/sqlite-vec 混合检索。"""

from __future__ import annotations

import logging

from sqlalchemy import case, func, select
from sqlalchemy.orm import Session

from ..design.design_models import KnowledgeItemRow
from .context_format import build_context_text
from .embedder_factory import get_embedder
from .index_builder import ensure_index_vectors, is_index_fresh, mark_index_fresh
from .keyword_retriever import retrieve_keyword
from .types import RagHit, RagResult
from .vector_index_sqlite import db_path, hybrid_search
from .vector_retriever import retrieve_vector

logger = logging.getLogger(__name__)


def _load_rows(
    db: Session,
    *,
    project_id: str,
    confirmed_only: bool,
) -> list[KnowledgeItemRow]:
    q = select(KnowledgeItemRow).where(KnowledgeItemRow.project_id == project_id)
    if confirmed_only:
        q = q.where(KnowledgeItemRow.confirmed.is_(True))
    return list(db.scalars(q.order_by(KnowledgeItemRow.created_at.desc()).limit(2000)).all())


def _merge_hits(primary: list[RagHit], secondary: list[RagHit], *, top_k: int) -> list[RagHit]:
    best: dict[str, RagHit] = {}
    for hit in primary + secondary:
        cur = best.get(hit.id)
        if cur is None or hit.score > cur.score:
            best[hit.id] = hit
    merged = sorted(best.values(), key=lambda h: h.score, reverse=True)
    return merged[: max(1, min(int(top_k), 20))]


def _project_fingerprint(db: Session, project_id: str) -> tuple[int, int, str, int, int, int, str]:
    """轻量聚合指纹，避免每次查询无条件加载 2000 条完整 ORM 正文。"""
    row = db.execute(
        select(
            func.count(KnowledgeItemRow.id),
            func.coalesce(
                func.sum(case((KnowledgeItemRow.confirmed.is_(True), 1), else_=0)),
                0,
            ),
            func.max(KnowledgeItemRow.created_at),
            func.coalesce(func.sum(func.length(KnowledgeItemRow.title)), 0),
            func.coalesce(func.sum(func.length(KnowledgeItemRow.content)), 0),
            func.coalesce(func.sum(func.length(KnowledgeItemRow.category)), 0),
            func.max(KnowledgeItemRow.category),
        ).where(KnowledgeItemRow.project_id == project_id)
    ).one()
    return (
        int(row[0] or 0),
        int(row[1] or 0),
        str(row[2] or ""),
        int(row[3] or 0),
        int(row[4] or 0),
        int(row[5] or 0),
        str(row[6] or ""),
    )


def _load_rows_by_ids(
    db: Session,
    *,
    project_id: str,
    ids: list[str],
    confirmed_only: bool,
) -> dict[str, KnowledgeItemRow]:
    if not ids:
        return {}
    q = select(KnowledgeItemRow).where(
        KnowledgeItemRow.project_id == project_id,
        KnowledgeItemRow.id.in_(ids),
    )
    if confirmed_only:
        q = q.where(KnowledgeItemRow.confirmed.is_(True))
    return {str(r.id): r for r in db.scalars(q).all()}


def retrieve_knowledge_context(
    db: Session,
    *,
    project_id: str,
    query: str,
    top_k: int = 5,
    confirmed_only: bool = False,
    score_threshold: float | None = None,
) -> dict:
    pid = (project_id or "").strip()
    if not pid:
        return RagResult(engine="none").to_dict()

    has_pending = bool(db.new or db.dirty or db.deleted)
    if has_pending:
        db.flush()

    embedder = get_embedder()
    embedder_name = str(getattr(embedder, "name", "") or "embedder")
    db_key = str(db_path().resolve())

    fp = _project_fingerprint(db, pid)
    total_cnt, confirmed_cnt = fp[0], fp[1]
    if total_cnt == 0 or (confirmed_only and confirmed_cnt == 0):
        return RagResult(engine="vector_v2", embedder=embedder_name).to_dict()

    all_rows: list[KnowledgeItemRow] | None = None
    rows: list[KnowledgeItemRow] | None = None
    rows_by_id: dict[str, KnowledgeItemRow] = {}
    fresh = (not has_pending) and is_index_fresh(
        pid, fingerprint=fp, embedder=embedder, db_key=db_key
    )

    try:
        from . import health as rag_health

        if not fresh:
            all_rows = _load_rows(db, project_id=pid, confirmed_only=False)
            rows = (
                [r for r in all_rows if bool(getattr(r, "confirmed", False))]
                if confirmed_only
                else all_rows
            )
            if not rows:
                return RagResult(engine="vector_v2", embedder=embedder_name).to_dict()
            rows_by_id = {str(r.id): r for r in rows}
            ensure_index_vectors(pid, all_rows, embedder)
            mark_index_fresh(pid, fingerprint=fp, embedder=embedder, db_key=db_key)

        q_vec = embedder.embed_query(query)
        search_k = min(max(int(top_k) * 4, 20), 50) if confirmed_only else top_k
        raw_hits, engine_tag = hybrid_search(
            pid, query=query, query_vector=q_vec, top_k=search_k
        )
        if fresh:
            hit_ids = [str(h["id"]) for h in raw_hits if h.get("id")]
            rows_by_id = _load_rows_by_ids(
                db, project_id=pid, ids=hit_ids, confirmed_only=confirmed_only
            )
        vector_hits = [
            RagHit(
                id=str(h["id"]),
                score=float(h["score"]),
                title=str(h.get("title") or ""),
                category=str(h.get("category") or ""),
            )
            for h in raw_hits
        ]
        vector_hits = [h for h in vector_hits if h.id in rows_by_id][: max(1, int(top_k))]
        rag_health.record_success(embedder=f"{embedder_name}:{engine_tag}")
        engine = f"{embedder_name}+{engine_tag}"
        hits = vector_hits
    except (OSError, RuntimeError, ValueError, TypeError, KeyError) as exc:
        logger.warning("hybrid retrieve failed, fallback legacy: %s", exc)
        if rows is None:
            all_rows = _load_rows(db, project_id=pid, confirmed_only=False)
            rows = (
                [r for r in all_rows if bool(getattr(r, "confirmed", False))]
                if confirmed_only
                else all_rows
            )
            rows_by_id = {str(r.id): r for r in rows}
        try:
            from . import health as rag_health

            rag_health.record_failure(
                embedder=embedder_name,
                error=str(exc),
                fallback="legacy_vector+keyword",
            )
        except (OSError, RuntimeError, AttributeError) as health_exc:
            logger.debug("rag health record_failure skipped: %s", health_exc)
        vector_hits = retrieve_vector(rows, query=query, top_k=top_k)
        keyword_hits = retrieve_keyword(rows, query=query, top_k=top_k)
        if vector_hits and keyword_hits:
            hits = _merge_hits(vector_hits, keyword_hits, top_k=top_k)
            engine = f"{embedder_name}+keyword_fallback"
        elif vector_hits:
            hits = vector_hits
            engine = f"{embedder_name}_fallback"
        else:
            hits = keyword_hits
            engine = "keyword_v1"

    thr = 0.0 if score_threshold is None else float(score_threshold)
    if thr > 0:
        hits = [h for h in hits if float(h.score) >= thr]

    context = build_context_text(hits, rows_by_id)
    return RagResult(
        context_text=context,
        hits=hits,
        engine=engine,
        embedder=embedder_name,
    ).to_dict()


def retrieve_for_generation(
    db: Session,
    *,
    project_id: str,
    query: str,
    top_k: int | None = None,
    confirmed_only: bool = False,
    score_threshold: float | None = None,
) -> dict:
    """生成 / Chat 用检索：默认读取 AP_RAG_TOP_K / AP_RAG_SCORE_THRESHOLD。"""
    from ..ops.runtime_config import cfg_str

    if top_k is None:
        try:
            top_k = int(cfg_str("AP_RAG_TOP_K", "5") or 5)
        except ValueError:
            top_k = 5
    if score_threshold is None:
        try:
            score_threshold = float(cfg_str("AP_RAG_SCORE_THRESHOLD", "0.3") or 0.3)
        except ValueError:
            score_threshold = 0.3
    return retrieve_knowledge_context(
        db,
        project_id=project_id,
        query=query,
        top_k=top_k,
        confirmed_only=confirmed_only,
        score_threshold=score_threshold,
    )
