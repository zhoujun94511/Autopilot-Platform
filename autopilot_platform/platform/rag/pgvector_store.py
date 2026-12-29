"""PostgreSQL pgvector 向量存储与混合检索适配器。

仅在环境变量 ``AP_RAG_BACKEND=pgvector`` 时激活；
使用标准 SQLAlchemy ``text()`` 查询（余弦距离 ``embedding <=> :q_vec`` +
``to_tsvector`` / ``plainto_tsquery`` + RRF 融合），支持以 mock Session 单元测试。
"""

from __future__ import annotations

import json
import logging
import os
import re
from contextlib import contextmanager
from typing import Any, Callable, Iterator, Sequence

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from .vector_index_sqlite import resolve_rerank_fn, rrf_score
from .vector_store_base import RerankFn

logger = logging.getLogger(__name__)

_IDENT_RE = re.compile(r"^[a-zA-Z_][a-zA-Z0-9_]*$")


class PgVectorUnavailableError(RuntimeError):
    """pgvector 后端未启用或数据库未安装 vector 扩展时抛出。"""


def is_pgvector_backend_enabled() -> bool:
    """仅当 AP_RAG_BACKEND=pgvector 时返回 True。"""
    return (os.environ.get("AP_RAG_BACKEND") or "").strip().lower() == "pgvector"


def format_pgvector(vec: Sequence[float]) -> str:
    """将浮点向量序列化为 pgvector 文本字面量（如 ``[0.1,0.2]``）。"""
    if not vec:
        return "[]"
    return "[" + ",".join(f"{float(x):.8g}" for x in vec) + "]"


def parse_pgvector(raw: Any) -> list[float]:
    """将数据库返回的 pgvector 文本或序列解析为 ``list[float]``。"""
    if raw is None:
        return []
    if isinstance(raw, (list, tuple)):
        return [float(x) for x in raw]
    s = str(raw).strip()
    if not s or s == "[]":
        return []
    if s.startswith("[") and s.endswith("]"):
        try:
            parsed = json.loads(s)
            if isinstance(parsed, list):
                return [float(x) for x in parsed]
        except (ValueError, TypeError):
            parts = [p.strip() for p in s[1:-1].split(",") if p.strip()]
            return [float(p) for p in parts]
    return []


def _validate_identifier(name: str) -> str:
    cleaned = (name or "").strip()
    if not _IDENT_RE.match(cleaned):
        raise ValueError(f"Invalid SQL identifier: {name!r}")
    return cleaned


class PgVectorStore:
    """基于 PostgreSQL pgvector + tsvector RRF 的 ``VectorStore`` 实现。"""

    def __init__(
        self,
        session_factory: Callable[[], Any] | None = None,
        *,
        table_name: str = "rag_index_items",
        meta_table_name: str = "rag_project_meta",
        rrf_k: int = 60,
        rerank_fn: RerankFn | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._table = _validate_identifier(table_name)
        self._meta_table = _validate_identifier(meta_table_name)
        self._rrf_k = max(1, int(rrf_k))
        self._rerank_fn = rerank_fn

    @contextmanager
    def _open_session(self) -> Iterator[Any]:
        factory = self._session_factory
        if factory is None:
            try:
                from ..core.db import SessionLocal

                factory = SessionLocal
            except (ImportError, AttributeError) as exc:
                raise PgVectorUnavailableError(
                    "No SQLAlchemy session_factory provided and core.db.SessionLocal unavailable"
                ) from exc

        sess = factory()
        if hasattr(sess, "__enter__") and hasattr(sess, "__exit__"):
            with sess as managed:
                yield managed
            return
        try:
            yield sess
        finally:
            close_fn = getattr(sess, "close", None)
            if callable(close_fn):
                close_fn()

    def ensure_extension(self, session: Any) -> bool:
        """检查目标 PostgreSQL 数据库是否已安装 ``vector`` 扩展。"""
        try:
            row = session.execute(
                text("SELECT 1 FROM pg_extension WHERE extname = 'vector'")
            ).fetchone()
            return row is not None
        except (SQLAlchemyError, RuntimeError, AttributeError) as exc:
            logger.debug("pgvector extension check failed: %s", exc)
            return False

    def _require_enabled(self) -> None:
        if not is_pgvector_backend_enabled():
            raise PgVectorUnavailableError(
                "PgVectorStore requires AP_RAG_BACKEND=pgvector"
            )

    def load_project(self, project_id: str) -> dict[str, Any]:
        self._require_enabled()
        pid = (project_id or "").strip() or "default"
        with self._open_session() as session:
            meta_row = session.execute(
                text(
                    f"SELECT embedder, embedder_model, embedding_dim "
                    f"FROM {self._meta_table} WHERE project_id = :project_id"
                ),
                {"project_id": pid},
            ).mappings().first()
            embedder = str(meta_row["embedder"] or "") if meta_row else ""
            embedder_model = str(meta_row["embedder_model"] or "") if meta_row else ""
            dim = int(meta_row["embedding_dim"] or 0) if meta_row else 0

            rows = session.execute(
                text(
                    f"SELECT item_id, content_hash, title, category, content, embedding "
                    f"FROM {self._table} WHERE project_id = :project_id"
                ),
                {"project_id": pid},
            ).mappings().all()

            items: dict[str, Any] = {}
            for row in rows:
                vec = parse_pgvector(row["embedding"])
                items[str(row["item_id"])] = {
                    "content_hash": str(row["content_hash"] or ""),
                    "title": str(row["title"] or ""),
                    "category": str(row["category"] or ""),
                    "content": str(row["content"] or ""),
                    "vector": vec,
                }
                if not dim and vec:
                    dim = len(vec)

            return {
                "schema_version": 2,
                "project_id": pid,
                "embedder": embedder,
                "embedder_model": embedder_model,
                "embedding_dim": dim,
                "items": items,
            }

    def save_project(self, project_id: str, data: dict[str, Any]) -> str:
        self._require_enabled()
        pid = (project_id or "").strip() or "default"
        embedder = str(data.get("embedder") or "")
        embedder_model = str(data.get("embedder_model") or "")
        items = dict(data.get("items") or {})
        dim = int(data.get("embedding_dim") or 0)
        if not dim:
            for info in items.values():
                if isinstance(info, dict) and info.get("vector"):
                    dim = len(info["vector"])
                    break

        with self._open_session() as session:
            session.execute(
                text(
                    f"INSERT INTO {self._meta_table} "
                    "(project_id, embedder, embedder_model, embedding_dim) "
                    "VALUES (:project_id, :embedder, :embedder_model, :embedding_dim) "
                    "ON CONFLICT (project_id) DO UPDATE SET "
                    "embedder = EXCLUDED.embedder, "
                    "embedder_model = EXCLUDED.embedder_model, "
                    "embedding_dim = EXCLUDED.embedding_dim"
                ),
                {
                    "project_id": pid,
                    "embedder": embedder,
                    "embedder_model": embedder_model,
                    "embedding_dim": dim,
                },
            )
            session.execute(
                text(f"DELETE FROM {self._table} WHERE project_id = :project_id"),
                {"project_id": pid},
            )
            for rid, info in items.items():
                if not isinstance(info, dict):
                    continue
                vec = info.get("vector") or []
                vec_lit = format_pgvector(vec) if vec else None
                session.execute(
                    text(
                        f"INSERT INTO {self._table} "
                        "(project_id, item_id, content_hash, title, category, content, embedding) "
                        "VALUES (:project_id, :item_id, :content_hash, :title, :category, :content, :embedding)"
                    ),
                    {
                        "project_id": pid,
                        "item_id": str(rid),
                        "content_hash": str(info.get("content_hash") or ""),
                        "title": str(info.get("title") or ""),
                        "category": str(info.get("category") or ""),
                        "content": str(info.get("content") or ""),
                        "embedding": vec_lit,
                    },
                )
            commit_fn = getattr(session, "commit", None)
            if callable(commit_fn):
                commit_fn()
        return f"pgvector://{self._table}/{pid}"

    def clear_project(self, project_id: str) -> None:
        self._require_enabled()
        pid = (project_id or "").strip() or "default"
        with self._open_session() as session:
            session.execute(
                text(f"DELETE FROM {self._table} WHERE project_id = :project_id"),
                {"project_id": pid},
            )
            session.execute(
                text(f"DELETE FROM {self._meta_table} WHERE project_id = :project_id"),
                {"project_id": pid},
            )
            commit_fn = getattr(session, "commit", None)
            if callable(commit_fn):
                commit_fn()

    def delete_item(self, project_id: str, item_id: str) -> None:
        self._require_enabled()
        pid = (project_id or "").strip() or "default"
        rid = (item_id or "").strip()
        if not rid:
            return
        with self._open_session() as session:
            session.execute(
                text(
                    f"DELETE FROM {self._table} "
                    "WHERE project_id = :project_id AND item_id = :item_id"
                ),
                {"project_id": pid, "item_id": rid},
            )
            commit_fn = getattr(session, "commit", None)
            if callable(commit_fn):
                commit_fn()

    def hybrid_search(
        self,
        project_id: str,
        *,
        query: str,
        query_vector: Sequence[float],
        top_k: int = 5,
        rerank_fn: RerankFn | None = None,
    ) -> tuple[list[dict[str, Any]], str]:
        """pgvector 余弦距离 + PostgreSQL FTS (to_tsvector/plainto_tsquery) + RRF 融合。"""
        self._require_enabled()
        pid = (project_id or "").strip() or "default"
        k = max(1, min(int(top_k), 50))
        cand_limit = max(k * 4, 20)
        q_vec = [float(x) for x in query_vector]
        q_text = (query or "").strip()

        vec_ranks: dict[str, int] = {}
        fts_ranks: dict[str, int] = {}
        cos_scores: dict[str, float] = {}
        meta_by_id: dict[str, tuple[str, str]] = {}

        with self._open_session() as session:
            if not self.ensure_extension(session):
                raise PgVectorUnavailableError(
                    "PostgreSQL pgvector extension ('vector') is unavailable"
                )

            if q_vec:
                q_lit = format_pgvector(q_vec)
                vec_rows = session.execute(
                    text(
                        f"SELECT item_id, title, category, "
                        "(embedding <=> :q_vec) AS dist "
                        f"FROM {self._table} "
                        "WHERE project_id = :project_id AND embedding IS NOT NULL "
                        "ORDER BY embedding <=> :q_vec "
                        "LIMIT :limit"
                    ),
                    {"project_id": pid, "q_vec": q_lit, "limit": cand_limit},
                ).mappings().all()
                rank_idx = 0
                for row in vec_rows:
                    iid = str(row["item_id"])
                    dist = row.get("dist")
                    if dist is None:
                        continue
                    sim = max(0.0, min(1.0, 1.0 - float(dist)))
                    meta_by_id[iid] = (
                        str(row.get("title") or ""),
                        str(row.get("category") or ""),
                    )
                    if sim > 0.0:
                        rank_idx += 1
                        vec_ranks[iid] = rank_idx
                        cos_scores[iid] = sim

            if q_text:
                fts_rows = session.execute(
                    text(
                        f"SELECT item_id, title, category, "
                        "ts_rank("
                        "  to_tsvector('simple', coalesce(title, '') || ' ' || coalesce(content, '') || ' ' || coalesce(category, '')), "
                        "  plainto_tsquery('simple', :query)"
                        ") AS fts_score "
                        f"FROM {self._table} "
                        "WHERE project_id = :project_id "
                        "  AND to_tsvector('simple', coalesce(title, '') || ' ' || coalesce(content, '') || ' ' || coalesce(category, '')) "
                        "      @@ plainto_tsquery('simple', :query) "
                        "ORDER BY fts_score DESC "
                        "LIMIT :limit"
                    ),
                    {"project_id": pid, "query": q_text, "limit": cand_limit},
                ).mappings().all()
                for idx, row in enumerate(fts_rows, start=1):
                    iid = str(row["item_id"])
                    fts_ranks[iid] = idx
                    meta_by_id.setdefault(
                        iid,
                        (
                            str(row.get("title") or ""),
                            str(row.get("category") or ""),
                        ),
                    )

        all_ids = set(vec_ranks.keys()) | set(fts_ranks.keys())
        max_rrf = rrf_score(1, 1, k=self._rrf_k)
        fused: list[tuple[str, float, float, float]] = []

        for iid in all_ids:
            v_rank = vec_ranks.get(iid)
            f_rank = fts_ranks.get(iid)
            cos_sim = cos_scores.get(iid, 0.0)
            if fts_ranks:
                raw_rrf = rrf_score(v_rank, f_rank, k=self._rrf_k)
                norm_rrf = (raw_rrf / max_rrf) if max_rrf > 0 else 0.0
                if v_rank is not None and f_rank is not None:
                    score = min(1.0, max(cos_sim, norm_rrf))
                elif v_rank is not None:
                    score = min(1.0, cos_sim)
                else:
                    score = min(1.0, norm_rrf)
            else:
                raw_rrf = 0.0
                score = min(1.0, cos_sim)

            if score > 0.0:
                fused.append((iid, score, raw_rrf, cos_sim))

        fused.sort(key=lambda item: (item[1], item[2], item[3]), reverse=True)
        hits: list[dict[str, Any]] = []
        for iid, score, _raw_rrf, _cos_sim in fused[:k]:
            title, category = meta_by_id.get(iid, ("", ""))
            hits.append(
                {
                    "id": iid,
                    "score": float(score),
                    "title": title,
                    "category": category,
                }
            )

        if vec_ranks and fts_ranks:
            engine = "pgvector+tsvector+rrf"
        elif fts_ranks:
            engine = "pgvector_tsvector"
        else:
            engine = "pgvector"

        active_reranker = resolve_rerank_fn(rerank_fn or self._rerank_fn)
        if active_reranker is not None and hits:
            hits = list(active_reranker(query, hits))[:k]
            engine = f"{engine}+rerank"

        return hits, engine


def get_pgvector_store(
    session_factory: Callable[[], Any] | None = None,
    *,
    rerank_fn: RerankFn | None = None,
) -> PgVectorStore | None:
    """当且仅当 ``AP_RAG_BACKEND=pgvector`` 时返回 ``PgVectorStore`` 实例，否则返回 ``None``。"""
    if not is_pgvector_backend_enabled():
        return None
    return PgVectorStore(session_factory=session_factory, rerank_fn=rerank_fn)
