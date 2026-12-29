"""RAG 文本分块：段落/句界感知（含 CJK 标点）+ 滑动窗口重叠。"""

from __future__ import annotations

_SENTENCE_BREAKS = frozenset("。！？；.!?;")


def _find_split_point(text: str, start: int, end: int, min_split: int) -> int:
    """在 [min_split, end] 内优先寻找段落、换行、句末标点或空白切分点。"""
    window_start = max(start + 1, min_split)

    para_idx = text.rfind("\n\n", window_start, end)
    if para_idx != -1:
        return para_idx + 2

    nl_idx = text.rfind("\n", window_start, end)
    if nl_idx != -1:
        return nl_idx + 1

    for idx in range(end - 1, window_start - 1, -1):
        if text[idx] in _SENTENCE_BREAKS:
            return idx + 1

    for idx in range(end - 1, window_start - 1, -1):
        if text[idx].isspace():
            return idx + 1

    return end


def chunk_text(
    text: str,
    *,
    max_chars: int = 800,
    overlap: int = 120,
) -> list[str]:
    """将长文本按段落/句界切分为带滑动重叠的分块。

    - 空文本或纯空白返回 ``[]``。
    - 长度不超过 ``max_chars`` 的非空文本直接返回 ``[text]``。
    - 长文本优先在段落 ``\\n\\n``、换行 ``\\n``、中英文句末标点（``。！？；.!?;``）处断开，
      并在相邻分块之间保留 ``overlap`` 字符的重叠窗口。
    """
    if not text or not text.strip():
        return []

    limit = max(1, int(max_chars))
    if len(text) <= limit:
        return [text]

    step_overlap = max(0, min(int(overlap), limit - 1)) if limit > 1 else 0
    chunks: list[str] = []
    n = len(text)
    start = 0

    while start < n:
        end = min(start + limit, n)
        if end < n:
            min_split = start + max(step_overlap + 1, limit // 3)
            split_end = _find_split_point(text, start, end, min_split)
        else:
            split_end = end

        piece = text[start:split_end].strip()
        if piece:
            chunks.append(piece)

        if split_end >= n:
            break

        next_start = max(start + 1, split_end - step_overlap)
        start = next_start

    return chunks
