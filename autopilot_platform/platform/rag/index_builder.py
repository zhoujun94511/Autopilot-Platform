"""根据知识条目增量构建 / 刷新向量索引。"""

from __future__ import annotations

import hashlib
import threading
from typing import Any, Sequence

from . import vector_index_sqlite as sqlite_store
from .vector_index_store import load_index, save_index

_PROJECT_LOCKS_GUARD = threading.Lock()
_PROJECT_LOCKS: dict[str, threading.RLock] = {}
_FRESHNESS_GUARD = threading.Lock()
_FRESHNESS_CACHE: dict[tuple[str, str], tuple[str, str, Any]] = {}


def is_index_fresh(
    project_id: str,
    *,
    fingerprint: Any,
    embedder: Any,
    db_key: str = "",
) -> bool:
    pid = (project_id or "").strip() or "default"
    embedder_name = str(getattr(embedder, "name", "") or "")
    embedder_model = str(getattr(embedder, "model", "") or "")
    with _FRESHNESS_GUARD:
        cached = _FRESHNESS_CACHE.get((db_key, pid))
    return cached == (embedder_name, embedder_model, fingerprint)


def mark_index_fresh(
    project_id: str,
    *,
    fingerprint: Any,
    embedder: Any,
    db_key: str = "",
) -> None:
    pid = (project_id or "").strip() or "default"
    embedder_name = str(getattr(embedder, "name", "") or "")
    embedder_model = str(getattr(embedder, "model", "") or "")
    with _FRESHNESS_GUARD:
        _FRESHNESS_CACHE[(db_key, pid)] = (embedder_name, embedder_model, fingerprint)


def invalidate_freshness(project_id: str | None = None) -> None:
    with _FRESHNESS_GUARD:
        if project_id is None:
            _FRESHNESS_CACHE.clear()
            return
        pid = (project_id or "").strip() or "default"
        for k in [k for k in _FRESHNESS_CACHE if k[1] == pid]:
            _FRESHNESS_CACHE.pop(k, None)


def _project_lock(project_id: str) -> threading.RLock:
    pid = (project_id or "").strip() or "default"
    with _PROJECT_LOCKS_GUARD:
        lock = _PROJECT_LOCKS.get(pid)
        if lock is None:
            lock = threading.RLock()
            _PROJECT_LOCKS[pid] = lock
        return lock


def _content_hash(title: str, content: str, category: str) -> str:
    blob = f"{title}\n{content}\n{category}".encode("utf-8")
    return hashlib.sha1(blob).hexdigest()


def ensure_index_vectors(
    project_id: str,
    rows: Sequence[Any],
    embedder: Any,
) -> dict[str, list[float]]:
    """返回 id -> vector；缺项或内容变更时增量嵌入并落盘（不在项目锁内发起远程嵌入请求）。"""
    embedder_name = str(getattr(embedder, "name", "") or "")
    embedder_model = str(getattr(embedder, "model", "") or "")

    # 阶段 1：短锁内快照待嵌入项与待删除项
    with _project_lock(project_id):
        idx = load_index(project_id)
        items: dict[str, Any] = dict(idx.get("items") or {})
        invalidated = (idx.get("embedder") or "") != embedder_name or (
            bool(embedder_model) and (idx.get("embedder_model") or "") != embedder_model
        )
        if invalidated:
            items = {}

        need_ids: list[str] = []
        need_texts: list[str] = []
        meta: dict[str, dict[str, str]] = {}
        meta_updated_ids: list[str] = []

        live_ids = set()
        for row in rows:
            rid = str(getattr(row, "id", "") or "")
            if not rid:
                continue
            live_ids.add(rid)
            title = str(getattr(row, "title", "") or "")
            content = str(getattr(row, "content", "") or "")
            category = str(getattr(row, "category", "") or "")
            ch = _content_hash(title, content, category)
            meta[rid] = {
                "content_hash": ch,
                "title": title,
                "category": category,
                "content": content,
            }
            old = items.get(rid) or {}
            if old.get("content_hash") != ch or not old.get("vector"):
                need_ids.append(rid)
                need_texts.append(f"{title}\n{content}\n{category}")
            else:
                if (
                    old.get("content") != content
                    or old.get("title") != title
                    or old.get("category") != category
                ):
                    meta_updated_ids.append(rid)

        dead_ids = [k for k in items if k not in live_ids]
        if not invalidated and not need_texts and not dead_ids and not meta_updated_ids:
            return {
                rid: list(info.get("vector") or [])
                for rid, info in items.items()
                if info.get("vector")
            }

    # 阶段 2：锁外调用远程/本地嵌入器，避免阻塞同项目其他查询
    computed_vectors: list[list[float]] = []
    if need_texts:
        raw_vecs = embedder.embed_texts(need_texts)
        computed_vectors = [[float(x) for x in vec] for vec in raw_vecs]

    # 阶段 3：短锁内合并并增量落盘
    with _project_lock(project_id):
        latest_idx = load_index(project_id)
        latest_invalidated = (latest_idx.get("embedder") or "") != embedder_name or (
            bool(embedder_model) and (latest_idx.get("embedder_model") or "") != embedder_model
        )
        if latest_invalidated and not invalidated:
            # 阶段 1 未全量重算但阶段 3 发现索引被其他线程重建/清空：回退到全量安全重算，避免覆盖丢数据
            invalidate_freshness(project_id)
            return ensure_index_vectors(project_id, rows, embedder)
        items = {} if (invalidated or latest_invalidated) else dict(latest_idx.get("items") or {})
        dim = 0 if (invalidated or latest_invalidated) else int(latest_idx.get("embedding_dim") or 0)

        upserts: dict[str, dict[str, Any]] = {}
        for rid in meta_updated_ids:
            if rid in items and rid in meta:
                entry = dict(items[rid])
                entry["content"] = meta[rid]["content"]
                entry["title"] = meta[rid]["title"]
                entry["category"] = meta[rid]["category"]
                items[rid] = entry
                upserts[rid] = entry

        for rid, vec in zip(need_ids, computed_vectors):
            entry = {
                "content_hash": meta[rid]["content_hash"],
                "title": meta[rid]["title"],
                "category": meta[rid]["category"],
                "content": meta[rid]["content"],
                "vector": vec,
            }
            items[rid] = entry
            upserts[rid] = entry
            if not dim and vec:
                dim = len(vec)

        actual_dead = [k for k in list(items.keys()) if k not in live_ids]
        for dead in actual_dead:
            items.pop(dead, None)

        if invalidated or latest_invalidated:
            save_index(
                project_id,
                {
                    "embedder": embedder_name,
                    "embedder_model": embedder_model,
                    "embedding_dim": dim,
                    "items": items,
                },
            )
        elif upserts or actual_dead:
            sqlite_store.upsert_project_items(
                project_id,
                embedder=embedder_name,
                embedder_model=embedder_model,
                embedding_dim=dim,
                upserts=upserts,
                deletes=actual_dead,
            )
        return {
            rid: list(info.get("vector") or [])
            for rid, info in items.items()
            if info.get("vector")
        }
