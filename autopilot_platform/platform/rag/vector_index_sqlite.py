"""知识向量索引：本地 SQLite + FTS5 +（可选）sqlite-vec。

- 向量 float32 BLOB；FTS5 召回；sqlite-vec / Python 精排
- 单库多项目（``project_id``）
- 嵌入器本地/远程由 ``embedder_factory`` 决定（hashing | openai | auto）
"""

from __future__ import annotations

import importlib
import logging
import math
import os
import re
import sqlite3
import struct
import threading
from pathlib import Path
from typing import Any, Callable, Sequence
from ..core.settings import data_dir
from .vector_store_base import RerankFn

logger = logging.getLogger(__name__)
_lock = threading.RLock()  # 兼容旧测试/外部引用
_PATH_LOCKS_GUARD = threading.Lock()
_PATH_LOCKS: dict[str, threading.RLock] = {}
_INITIALIZED_PATHS: set[str] = set()
_FTS_AVAILABLE: dict[str, bool] = {}
_SQLITE_VEC_LOCK = threading.Lock()
_SQLITE_VEC_UNSET = object()
_sqlite_vec_module: Any = _SQLITE_VEC_UNSET


def _path_lock(path: Path) -> threading.RLock:
    key = str(path.resolve())
    with _PATH_LOCKS_GUARD:
        lk = _PATH_LOCKS.get(key)
        if lk is None:
            lk = threading.RLock()
            _PATH_LOCKS[key] = lk
        return lk

_SCHEMA = """
CREATE TABLE IF NOT EXISTS project_meta (
  project_id TEXT PRIMARY KEY,
  embedder TEXT NOT NULL DEFAULT '',
  embedder_model TEXT NOT NULL DEFAULT '',
  embedding_dim INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS index_items (
  project_id TEXT NOT NULL,
  item_id TEXT NOT NULL,
  content_hash TEXT NOT NULL DEFAULT '',
  title TEXT NOT NULL DEFAULT '',
  category TEXT NOT NULL DEFAULT '',
  content TEXT NOT NULL DEFAULT '',
  embedding BLOB,
  PRIMARY KEY (project_id, item_id)
);
CREATE INDEX IF NOT EXISTS idx_items_project ON index_items(project_id);
"""


def db_path() -> Path:
    d = data_dir() / "rag_index"
    d.mkdir(parents=True, exist_ok=True)
    return d / "vectors.sqlite"


def _cfg_bool(name: str, default: str = "1") -> bool:
    return (os.environ.get(name) or default).strip().lower() not in (
        "0",
        "false",
        "no",
        "off",
        "",
    )


def _cfg_int(name: str, default: int) -> int:
    try:
        return int((os.environ.get(name) or str(default)).strip())
    except ValueError:
        return default


def hybrid_enabled() -> bool:
    try:
        from ..ops.runtime_config import cfg_bool

        return cfg_bool("AP_RAG_HYBRID", "1")
    except (ImportError, AttributeError, TypeError, ValueError, RuntimeError):
        return _cfg_bool("AP_RAG_HYBRID", "1")


def fts_candidate_k(top_k: int, query: str) -> int:
    try:
        from ..ops.runtime_config import cfg_int

        factor = cfg_int("AP_RAG_FTS_FACTOR", "40", minimum=5)
        max_k = cfg_int("AP_RAG_FTS_MAX_CANDIDATES", "800", minimum=50)
    except (ImportError, AttributeError, TypeError, ValueError, RuntimeError):
        factor = _cfg_int("AP_RAG_FTS_FACTOR", 40)
        max_k = _cfg_int("AP_RAG_FTS_MAX_CANDIDATES", 800)
    tokens = max(1, len(re.findall(r"\w+", query or "", flags=re.UNICODE)))
    # 长查询略增候选
    if tokens >= 8:
        factor = int(factor * 1.25)
    return max(int(top_k), min(int(top_k) * int(factor), int(max_k)))


def embedding_to_blob(vec: Sequence[float]) -> bytes:
    return struct.pack(f"{len(vec)}f", *[float(x) for x in vec])


def blob_to_embedding(buf: bytes | None) -> list[float]:
    if not buf:
        return []
    n = len(buf) // 4
    if n <= 0:
        return []
    return list(struct.unpack(f"{n}f", buf[: n * 4]))


def _cosine(a: Sequence[float], b: Sequence[float]) -> float:
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = 0.0
    na = 0.0
    nb = 0.0
    for x, y in zip(a, b):
        dot += float(x) * float(y)
        na += float(x) * float(x)
        nb += float(y) * float(y)
    denom = math.sqrt(na) * math.sqrt(nb)
    return (dot / denom) if denom else 0.0


def escape_fts5_query(query: str) -> str:
    """参照 TestPilot：特殊字符 / 操作符时改为短语查询。"""
    q = (query or "").strip()
    if not q:
        return '""'
    specials = set('-#:*^+@(){}"[]~')
    ops = (" AND ", " OR ", " NOT ", " NEAR ")
    q_upper = f" {q.upper()} "
    if any(ch in q for ch in specials) or any(op in q_upper for op in ops):
        inner = q.replace('"', " ")
        return f'"{inner}"'
    return q


def _get_sqlite_vec_module() -> Any | None:
    """Cache sqlite_vec package availability once per process."""
    global _sqlite_vec_module
    if _sqlite_vec_module is not _SQLITE_VEC_UNSET:
        return _sqlite_vec_module
    with _SQLITE_VEC_LOCK:
        if _sqlite_vec_module is not _SQLITE_VEC_UNSET:
            return _sqlite_vec_module
        try:
            import sqlite_vec
        except ImportError:
            _sqlite_vec_module = None
        else:
            _sqlite_vec_module = sqlite_vec
        return _sqlite_vec_module


def load_sqlite_vec(conn: sqlite3.Connection) -> bool:
    """尝试加载 sqlite-vec；成功返回 True（可调用 vec_distance_cosine）。"""
    path = (
        os.environ.get("AP_SQLITE_VEC_PATH")
        or os.environ.get("SQLITE_VEC_EXTENSION_PATH")
        or ""
    ).strip()
    has_ext_path = bool(path and os.path.isfile(path))
    vec_mod = _get_sqlite_vec_module()
    if not has_ext_path and vec_mod is None:
        return False

    try:
        conn.enable_load_extension(True)
    except (AttributeError, sqlite3.Error):
        return False

    if has_ext_path:
        try:
            conn.load_extension(path)
        except (OSError, sqlite3.Error, AttributeError) as exc:
            logger.debug("load sqlite-vec path failed: %s", exc)

    if vec_mod is not None and hasattr(vec_mod, "load"):
        try:
            vec_mod.load(conn)
        except (AttributeError, OSError, sqlite3.Error):
            pass

    try:
        conn.execute("SELECT vec_version()").fetchone()
        return True
    except sqlite3.OperationalError:
        try:
            # 某些版本无 vec_version，用距离函数探测
            buf = embedding_to_blob([0.0, 1.0])
            conn.execute("SELECT vec_distance_cosine(?, ?)", (buf, buf)).fetchone()
            return True
        except sqlite3.OperationalError:
            return False


def _ensure_fts(conn: sqlite3.Connection) -> bool:
    try:
        conn.execute(
            """
            CREATE VIRTUAL TABLE IF NOT EXISTS knowledge_fts
            USING fts5(
                project_id UNINDEXED,
                item_id UNINDEXED,
                content,
                tokenize = 'porter unicode61'
            )
            """
        )
        return True
    except sqlite3.OperationalError as exc:
        logger.warning("FTS5 unavailable: %s", exc)
        return False


_CJK_RE = re.compile(
    r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\u3040-\u30ff\uac00-\ud7af]"
)


def _connect(path: Path | None = None) -> sqlite3.Connection:
    p = path or db_path()
    key = str(p.resolve())
    file_missing = not p.exists()
    needs_init = (key not in _INITIALIZED_PATHS) or file_missing
    conn = sqlite3.connect(str(p), timeout=30, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA busy_timeout=30000")
    except sqlite3.OperationalError:
        pass
    if needs_init:
        with _path_lock(p):
            if (key not in _INITIALIZED_PATHS) or file_missing:
                try:
                    conn.execute("PRAGMA journal_mode=WAL")
                except sqlite3.OperationalError:
                    pass
                conn.executescript(_SCHEMA)
                meta_cols = {
                    str(r["name"])
                    for r in conn.execute("PRAGMA table_info(project_meta)").fetchall()
                }
                if "embedder_model" not in meta_cols:
                    try:
                        conn.execute(
                            "ALTER TABLE project_meta ADD COLUMN embedder_model TEXT NOT NULL DEFAULT ''"
                        )
                    except sqlite3.OperationalError:
                        pass
                _FTS_AVAILABLE[key] = _ensure_fts(conn)
                conn.commit()
                _INITIALIZED_PATHS.add(key)
    return conn


def ensure_db() -> Path:
    """Create vector index directory/file and apply schema if missing."""
    p = db_path()
    conn = _connect(p)
    conn.close()
    return p


def load_project(project_id: str) -> dict[str, Any]:
    pid = (project_id or "").strip() or "default"
    p = db_path()
    with _path_lock(p):
        conn = _connect(p)
        try:
            meta = conn.execute(
                "SELECT embedder, embedder_model, embedding_dim FROM project_meta WHERE project_id=?",
                (pid,),
            ).fetchone()
            embedder = str(meta["embedder"]) if meta else ""
            embedder_model = str(meta["embedder_model"] or "") if meta else ""
            dim = int(meta["embedding_dim"] or 0) if meta else 0
            rows = conn.execute(
                "SELECT item_id, content_hash, title, category, content, embedding "
                "FROM index_items WHERE project_id=?",
                (pid,),
            ).fetchall()
            items: dict[str, Any] = {}
            for row in rows:
                vec = blob_to_embedding(row["embedding"])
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
        finally:
            conn.close()


def upsert_project_items(
    project_id: str,
    *,
    embedder: str,
    embedder_model: str = "",
    embedding_dim: int = 0,
    upserts: dict[str, dict[str, Any]] | None = None,
    deletes: Sequence[str] = (),
) -> Path:
    """增量更新指定 item_id（避免仅少量变更时全表 DELETE + 重插）。"""
    pid = (project_id or "").strip() or "default"
    path = db_path()
    key = str(path.resolve())
    with _path_lock(path):
        conn = _connect(path)
        try:
            fts_ok = _FTS_AVAILABLE.get(key)
            if fts_ok is None:
                fts_ok = _ensure_fts(conn)
                _FTS_AVAILABLE[key] = fts_ok
            conn.execute(
                "INSERT INTO project_meta(project_id, embedder, embedder_model, embedding_dim) "
                "VALUES(?,?,?,?) "
                "ON CONFLICT(project_id) DO UPDATE SET "
                "embedder=excluded.embedder, "
                "embedder_model=excluded.embedder_model, "
                "embedding_dim=excluded.embedding_dim",
                (pid, str(embedder or ""), str(embedder_model or ""), int(embedding_dim or 0)),
            )
            del_ids = [str(rid).strip() for rid in deletes if str(rid).strip()]
            if del_ids:
                placeholders = ",".join("?" * len(del_ids))
                conn.execute(
                    f"DELETE FROM index_items WHERE project_id=? AND item_id IN ({placeholders})",
                    [pid, *del_ids],
                )
                if fts_ok:
                    try:
                        conn.execute(
                            f"DELETE FROM knowledge_fts WHERE project_id=? AND item_id IN ({placeholders})",
                            [pid, *del_ids],
                        )
                    except sqlite3.OperationalError:
                        pass
            for rid, info in (upserts or {}).items():
                if not isinstance(info, dict):
                    continue
                srid = str(rid)
                vec = info.get("vector") or []
                title = str(info.get("title") or "")
                category = str(info.get("category") or "")
                content = str(info.get("content") or "")
                blob = embedding_to_blob(vec) if vec else None
                conn.execute(
                    "INSERT INTO index_items"
                    "(project_id, item_id, content_hash, title, category, content, embedding) "
                    "VALUES(?,?,?,?,?,?,?) "
                    "ON CONFLICT(project_id, item_id) DO UPDATE SET "
                    "content_hash=excluded.content_hash, "
                    "title=excluded.title, "
                    "category=excluded.category, "
                    "content=excluded.content, "
                    "embedding=excluded.embedding",
                    (
                        pid,
                        srid,
                        str(info.get("content_hash") or ""),
                        title,
                        category,
                        content,
                        blob,
                    ),
                )
                if fts_ok:
                    fts_body = f"{title}\n{content}\n{category}".strip()
                    try:
                        conn.execute(
                            "DELETE FROM knowledge_fts WHERE project_id=? AND item_id=?",
                            (pid, srid),
                        )
                        conn.execute(
                            "INSERT INTO knowledge_fts(project_id, item_id, content) VALUES(?,?,?)",
                            (pid, srid, fts_body),
                        )
                    except sqlite3.OperationalError as exc:
                        logger.debug("fts upsert skip: %s", exc)
            conn.commit()
        finally:
            conn.close()
    return path


def save_project(project_id: str, data: dict[str, Any]) -> Path:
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
    path = db_path()
    key = str(path.resolve())
    with _path_lock(path):
        conn = _connect(path)
        try:
            fts_ok = _FTS_AVAILABLE.get(key)
            if fts_ok is None:
                fts_ok = _ensure_fts(conn)
                _FTS_AVAILABLE[key] = fts_ok
            conn.execute(
                "INSERT INTO project_meta(project_id, embedder, embedder_model, embedding_dim) "
                "VALUES(?,?,?,?) "
                "ON CONFLICT(project_id) DO UPDATE SET "
                "embedder=excluded.embedder, "
                "embedder_model=excluded.embedder_model, "
                "embedding_dim=excluded.embedding_dim",
                (pid, embedder, embedder_model, dim),
            )
            conn.execute("DELETE FROM index_items WHERE project_id=?", (pid,))
            if fts_ok:
                try:
                    conn.execute("DELETE FROM knowledge_fts WHERE project_id=?", (pid,))
                except sqlite3.OperationalError:
                    pass

            for rid, info in items.items():
                if not isinstance(info, dict):
                    continue
                vec = info.get("vector") or []
                title = str(info.get("title") or "")
                category = str(info.get("category") or "")
                content = str(info.get("content") or "")
                blob = embedding_to_blob(vec) if vec else None
                conn.execute(
                    "INSERT INTO index_items"
                    "(project_id, item_id, content_hash, title, category, content, embedding) "
                    "VALUES(?,?,?,?,?,?,?)",
                    (
                        pid,
                        str(rid),
                        str(info.get("content_hash") or ""),
                        title,
                        category,
                        content,
                        blob,
                    ),
                )
                if fts_ok:
                    fts_body = f"{title}\n{content}\n{category}".strip()
                    try:
                        conn.execute(
                            "INSERT INTO knowledge_fts(project_id, item_id, content) VALUES(?,?,?)",
                            (pid, str(rid), fts_body),
                        )
                    except sqlite3.OperationalError as exc:
                        logger.debug("fts insert skip: %s", exc)

            conn.commit()
        finally:
            conn.close()
    return path


def clear_project(project_id: str) -> None:
    pid = (project_id or "").strip() or "default"
    p = db_path()
    with _path_lock(p):
        conn = _connect(p)
        try:
            conn.execute("DELETE FROM index_items WHERE project_id=?", (pid,))
            conn.execute("DELETE FROM project_meta WHERE project_id=?", (pid,))
            try:
                conn.execute("DELETE FROM knowledge_fts WHERE project_id=?", (pid,))
            except sqlite3.OperationalError:
                pass
            conn.commit()
        finally:
            conn.close()


def delete_item(project_id: str, item_id: str) -> None:
    pid = (project_id or "").strip() or "default"
    rid = (item_id or "").strip()
    if not rid:
        return
    p = db_path()
    with _path_lock(p):
        conn = _connect(p)
        try:
            conn.execute(
                "DELETE FROM index_items WHERE project_id=? AND item_id=?",
                (pid, rid),
            )
            try:
                conn.execute(
                    "DELETE FROM knowledge_fts WHERE project_id=? AND item_id=?",
                    (pid, rid),
                )
            except sqlite3.OperationalError:
                pass
            conn.commit()
        finally:
            conn.close()


def rrf_score(
    vec_rank: int | None,
    fts_rank: int | None,
    *,
    k: int = 60,
) -> float:
    """Reciprocal Rank Fusion (RRF) 得分，接受 1-based 向量排名与 FTS 排名。"""
    denom_k = max(1, int(k))
    total = 0.0
    if vec_rank is not None and vec_rank >= 1:
        total += 1.0 / (denom_k + int(vec_rank))
    if fts_rank is not None and fts_rank >= 1:
        total += 1.0 / (denom_k + int(fts_rank))
    return total


def resolve_rerank_fn(rerank_fn: RerankFn | None = None) -> RerankFn | None:
    """解析精排回调：优先显式入参，其次读取环境变量 ``AP_RAG_RERANKER``。

    支持：
    - ``none`` / ``off`` / ``0`` -> 禁用精排（返回 None）
    - ``builtin`` 或留空 -> 使用内置零依赖词法交叉精排 ``builtin_lexical_rerank``
    - ``module:callable`` -> 加载外部自定义精排函数
    """
    if rerank_fn is not None:
        return rerank_fn
    spec = (os.environ.get("AP_RAG_RERANKER") or "").strip()
    low = spec.lower()
    if low in ("none", "off", "0", "false", "disabled"):
        return None
    if not spec or low == "builtin":
        from .reranker import builtin_lexical_rerank

        return builtin_lexical_rerank
    if ":" not in spec:
        return None
    mod_name, attr_name = spec.split(":", 1)
    try:
        mod = importlib.import_module(mod_name.strip())
        fn: Callable[..., Any] | None = getattr(mod, attr_name.strip(), None)
        return fn if callable(fn) else None
    except (ImportError, AttributeError, ValueError) as exc:
        logger.warning("AP_RAG_RERANKER load failed (%s): %s", spec, exc)
        return None


def _fuse_candidates(
    cos_items: list[tuple[str, float, str, str]],
    *,
    fts_ranks: dict[str, int],
    top_k: int,
    rrf_k: int = 60,
) -> list[tuple[str, float, str, str]]:
    """融合余弦相似度与 FTS5 排名：单源保持余弦分值，双源采用归一化 RRF 融合。"""
    if not fts_ranks:
        ordered = sorted(cos_items, key=lambda x: x[1], reverse=True)
        return [(iid, float(min(1.0, max(0.0, cos))), t, c) for iid, cos, t, c in ordered[: max(1, top_k)]]

    vec_sorted = sorted(
        [(iid, cos) for iid, cos, _t, _c in cos_items if cos > 0.0],
        key=lambda x: x[1],
        reverse=True,
    )
    vec_ranks = {iid: idx for idx, (iid, _cos) in enumerate(vec_sorted, start=1)}
    max_rrf = rrf_score(1, 1, k=rrf_k)

    fused: list[tuple[str, float, float, float, str, str]] = []
    for iid, cos, title, category in cos_items:
        v_rank = vec_ranks.get(iid)
        f_rank = fts_ranks.get(iid)
        cos_clamped = max(0.0, min(1.0, float(cos)))
        raw_rrf = rrf_score(v_rank, f_rank, k=rrf_k)
        norm_rrf = (raw_rrf / max_rrf) if max_rrf > 0 else 0.0
        if v_rank is not None and f_rank is not None:
            score = min(1.0, max(cos_clamped, norm_rrf))
        elif v_rank is not None:
            score = cos_clamped
        elif f_rank is not None:
            score = min(1.0, norm_rrf)
        else:
            score = 0.0
        fused.append((iid, float(score), raw_rrf, cos_clamped, title, category))

    fused.sort(key=lambda x: (x[1], x[2], x[3]), reverse=True)
    return [(iid, score, title, category) for iid, score, _rrf, _cos, title, category in fused[: max(1, top_k)]]


def _rank_python(
    rows: Sequence[Any],
    query_vec: list[float],
    *,
    top_k: int,
    fts_ranks: dict[str, int] | None = None,
    rrf_k: int = 60,
) -> list[tuple[str, float, str, str]]:
    cos_items: list[tuple[str, float, str, str]] = []
    q_len = len(query_vec)
    q_norm = math.sqrt(sum(x * x for x in query_vec)) if q_len else 0.0
    for row in rows:
        if isinstance(row, tuple):
            iid, emb, title, category = row
        else:
            iid = str(row["item_id"])
            emb = row["embedding"]
            title = str(row["title"] or "")
            category = str(row["category"] or "")
        vec = blob_to_embedding(emb)
        if q_norm and len(vec) == q_len:
            dot = sum(x * y for x, y in zip(query_vec, vec))
            v_norm = math.sqrt(sum(y * y for y in vec))
            cos = (dot / (q_norm * v_norm)) if v_norm else 0.0
        else:
            cos = 0.0
        cos_items.append((iid, max(0.0, cos), title, category))
    return _fuse_candidates(cos_items, fts_ranks=fts_ranks or {}, top_k=top_k, rrf_k=rrf_k)


def hybrid_search(
    project_id: str,
    *,
    query: str,
    query_vector: Sequence[float],
    top_k: int = 5,
    rerank_fn: RerankFn | None = None,
    rrf_k: int = 60,
) -> tuple[list[dict[str, Any]], str]:
    """FTS5 召回 → sqlite-vec(单条 SQL)/Python(锁外精排) + RRF 融合与可选 Rerank。"""
    pid = (project_id or "").strip() or "default"
    q_vec = [float(x) for x in query_vector]
    k = max(1, min(int(top_k), 50))
    active_reranker = resolve_rerank_fn(rerank_fn)
    pool_k = max(k * 3, 15) if active_reranker is not None else k
    has_cjk = bool(_CJK_RE.search(query or ""))
    min_restrict_candidates = max(pool_k * 3, 20)
    p = db_path()
    key = str(p.resolve())

    ranked: list[tuple[str, float, str, str]] | None = None
    py_rows: list[tuple[str, bytes, str, str]] = []
    content_by_id: dict[str, str] = {}
    fts_ranks: dict[str, int] = {}
    engine = "vector_scan"

    with _path_lock(p):
        conn = _connect(p)
        try:
            vec_ok = load_sqlite_vec(conn)
            fts_ok = _FTS_AVAILABLE.get(key)
            if fts_ok is None:
                try:
                    conn.execute("SELECT 1 FROM knowledge_fts LIMIT 1")
                    fts_ok = True
                except sqlite3.OperationalError:
                    fts_ok = False
                _FTS_AVAILABLE[key] = fts_ok

            candidate_ids: list[str] | None = None
            if hybrid_enabled() and fts_ok and (query or "").strip():
                cand_k = fts_candidate_k(pool_k, query)
                fts_q = escape_fts5_query(query)
                try:
                    fts_rows = conn.execute(
                        """
                        SELECT item_id FROM knowledge_fts
                        WHERE knowledge_fts MATCH ? AND project_id = ?
                        ORDER BY rank
                        LIMIT ?
                        """,
                        (fts_q, pid, cand_k),
                    ).fetchall()
                    if fts_rows:
                        fts_ids = [str(r["item_id"]) for r in fts_rows]
                        for idx, fid in enumerate(fts_ids, start=1):
                            fts_ranks[fid] = idx
                        if not has_cjk and len(fts_ids) >= min_restrict_candidates:
                            candidate_ids = fts_ids
                        engine = "fts5+vector+rrf"
                    else:
                        engine = "vector_scan"
                except sqlite3.OperationalError as exc:
                    logger.debug("fts match failed: %s", exc)
                    candidate_ids = None

            if vec_ok and q_vec:
                try:
                    q_blob = embedding_to_blob(q_vec)
                    if candidate_ids is not None:
                        placeholders = ",".join("?" * len(candidate_ids))
                        sql = (
                            "SELECT item_id, title, category, content, "
                            "vec_distance_cosine(embedding, ?) AS dist "
                            "FROM index_items "
                            f"WHERE project_id=? AND embedding IS NOT NULL AND item_id IN ({placeholders})"
                        )
                        dist_rows = conn.execute(sql, [q_blob, pid, *candidate_ids]).fetchall()
                    else:
                        dist_rows = conn.execute(
                            "SELECT item_id, title, category, content, "
                            "vec_distance_cosine(embedding, ?) AS dist "
                            "FROM index_items "
                            "WHERE project_id=? AND embedding IS NOT NULL",
                            (q_blob, pid),
                        ).fetchall()
                    if dist_rows:
                        cos_items: list[tuple[str, float, str, str]] = []
                        for row in dist_rows:
                            iid = str(row["item_id"])
                            dist = row["dist"]
                            if dist is None:
                                continue
                            content_by_id[iid] = str(row["content"] or "")
                            cos_items.append(
                                (
                                    iid,
                                    max(0.0, 1.0 - float(dist)),
                                    str(row["title"] or ""),
                                    str(row["category"] or ""),
                                )
                            )
                        ranked = _fuse_candidates(
                            cos_items,
                            fts_ranks=fts_ranks,
                            top_k=pool_k,
                            rrf_k=rrf_k,
                        )
                        engine = (
                            "fts5+sqlite_vec+rrf"
                            if (candidate_ids is not None or fts_ranks)
                            else "sqlite_vec"
                        )
                    else:
                        ranked = []
                except sqlite3.OperationalError:
                    ranked = None

            if ranked is None:
                if candidate_ids is not None:
                    placeholders = ",".join("?" * len(candidate_ids))
                    sql = (
                        f"SELECT item_id, title, category, content, embedding FROM index_items "
                        f"WHERE project_id=? AND item_id IN ({placeholders})"
                    )
                    rows = conn.execute(sql, [pid, *candidate_ids]).fetchall()
                else:
                    rows = conn.execute(
                        "SELECT item_id, title, category, content, embedding FROM index_items "
                        "WHERE project_id=?",
                        (pid,),
                    ).fetchall()
                py_rows = []
                for r in rows:
                    iid = str(r["item_id"])
                    content_by_id[iid] = str(r["content"] or "")
                    py_rows.append(
                        (
                            iid,
                            bytes(r["embedding"]) if r["embedding"] else b"",
                            str(r["title"] or ""),
                            str(r["category"] or ""),
                        )
                    )
        finally:
            conn.close()

    # Python 余弦精排在释放 SQLite 锁与连接之后执行
    if ranked is None:
        ranked = _rank_python(py_rows, q_vec, top_k=pool_k, fts_ranks=fts_ranks, rrf_k=rrf_k)

    hits: list[dict[str, Any]] = []
    for iid, score, title, category in ranked:
        if score <= 0:
            continue
        hits.append(
            {
                "id": iid,
                "score": score,
                "title": title,
                "category": category,
                "content": content_by_id.get(iid, ""),
            }
        )

    if active_reranker is not None and hits:
        hits = list(active_reranker(query, hits))[:k]
        engine = f"{engine}+rerank"
    else:
        hits = hits[:k]

    return hits, engine
