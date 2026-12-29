"""可插拔向量存储协议定义（SQLite / pgvector 等后端统一契约）。"""

from __future__ import annotations

from typing import Any, Callable, Protocol, Sequence, runtime_checkable

RerankFn = Callable[[str, list[dict[str, Any]]], list[dict[str, Any]]]


@runtime_checkable
class VectorStore(Protocol):
    """项目级向量索引存储与混合检索协议。"""

    def load_project(self, project_id: str) -> dict[str, Any]:
        ...

    def save_project(self, project_id: str, data: dict[str, Any]) -> Any:
        ...

    def clear_project(self, project_id: str) -> None:
        ...

    def delete_item(self, project_id: str, item_id: str) -> None:
        ...

    def hybrid_search(
        self,
        project_id: str,
        *,
        query: str,
        query_vector: Sequence[float],
        top_k: int = 5,
    ) -> tuple[list[dict[str, Any]], str]:
        ...
