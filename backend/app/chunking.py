# -*- coding: utf-8 -*-
"""语义分块（semantic chunking）。

替代固定字符窗口滑动切分：
1. 先按段落/中文句子标点切成语义单元，并保留原文字符偏移（用于回映射页码）；
2. 可选地用 embedding 计算相邻单元的余弦相似度；
3. 仅当相邻单元语义相近且合并后不超过最大长度时合并；相似度下降或超长处断开；
4. 过长且没有标点的单元按逗号/顿号/冒号或最大长度硬切；embedding 不可用时
   自动退化为句子边界 + 长度的结构切分（不丢内容、不抛异常）。

相比固定 CHUNK_SIZE/OVERLAP：不把一句话从中间截断、主题切换处自然分块，
同时仍保证每块长度可控，适合 RAG 检索片段与引用展示。
"""
from __future__ import annotations

import math
from collections.abc import Callable, Sequence

EmbedFn = Callable[[list[str]], list[list[float]]]

_SENTENCE_ENDS = set("。！？!?；;\n")
_SOFT_BREAKS = set("，,、：:")
Unit = tuple[str, int, int]  # (unit_text, start_offset, end_offset)


def _append_unit(units: list[Unit], text: str, start: int, end: int) -> None:
    raw = text[start:end]
    if not raw.strip():
        return
    lead = len(raw) - len(raw.lstrip())
    trailing = len(raw) - len(raw.rstrip())
    real_start = start + lead
    real_end = end - trailing
    if real_end > real_start:
        units.append((text[real_start:real_end], real_start, real_end))


def _split_long_unit(text: str, unit: Unit, max_chars: int) -> list[Unit]:
    """把超过 max_chars 的单句按软标点/硬窗口切开，保持连续且不丢字符。"""
    unit_text, start, end = unit
    if len(unit_text) <= max_chars:
        return [unit]
    pieces: list[Unit] = []
    cursor = 0
    length = len(unit_text)
    while cursor < length:
        limit = min(length, cursor + max_chars)
        if limit < length:
            cut = -1
            for idx in range(limit - 1, cursor + max(1, max_chars // 3) - 1, -1):
                if unit_text[idx] in _SOFT_BREAKS:
                    cut = idx + 1
                    break
            if cut > cursor:
                limit = cut
        segment = unit_text[cursor:limit]
        if segment.strip():
            sub_start = start + cursor
            sub_end = start + limit
            _append_unit(pieces, text, sub_start, sub_end)
        cursor = limit
    return pieces or [unit]


def split_semantic_units(text: str, *, max_chars: int = 500) -> list[Unit]:
    """按段落/句子标点切分为语义单元，返回 [(text, start, end)]。"""
    units: list[Unit] = []
    if not text or not text.strip():
        return units
    buf_start = 0
    for index, ch in enumerate(text):
        if ch in _SENTENCE_ENDS:
            _append_unit(units, text, buf_start, index + 1)
            buf_start = index + 1
    if buf_start < len(text):
        _append_unit(units, text, buf_start, len(text))

    bounded: list[Unit] = []
    for unit in units:
        bounded.extend(_split_long_unit(text, unit, max_chars))
    return bounded


def _cosine(a: Sequence[float], b: Sequence[float]) -> float:
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = sum(float(x) * float(y) for x, y in zip(a, b))
    norm_a = math.sqrt(sum(float(x) * float(x) for x in a))
    norm_b = math.sqrt(sum(float(y) * float(y) for y in b))
    if norm_a == 0.0 or norm_b == 0.0:
        return 0.0
    return dot / (norm_a * norm_b)


def _embedding_matrix(units: Sequence[Unit], embed_fn: EmbedFn | None) -> list[list[float]] | None:
    if embed_fn is None or len(units) <= 1:
        return None
    try:
        vectors = embed_fn([unit[0] for unit in units])
        if not isinstance(vectors, list) or len(vectors) != len(units):
            return None
        if any(not isinstance(vec, (list, tuple)) or not vec for vec in vectors):
            return None
        return [list(vec) for vec in vectors]
    except Exception:
        return None


def semantic_chunk_with_offsets(
    text: str,
    *,
    embed_fn: EmbedFn | None = None,
    threshold: float = 0.45,
    max_chars: int = 500,
    min_chars: int = 30,
) -> list[tuple[str, int]]:
    """语义分块，返回 [(chunk_text, start_offset)]。

    - embed_fn 调用失败/返回异常时自动退化为“句子/段落边界 + 最大长度”切分；
    - 不丢弃正文：过短片段会尽量与相邻片段合并且不超 max_chars；
    - start_offset 指向块在原文中的第一个非空白字符，便于页码/定位回映射。
    """
    if not text or not text.strip():
        return []
    max_chars = max(20, int(max_chars))
    min_chars = max(1, min(int(min_chars), max_chars))
    units = split_semantic_units(text, max_chars=max_chars)
    if not units:
        return []
    if len(units) == 1:
        return [(units[0][0], units[0][1])]

    embeddings = _embedding_matrix(units, embed_fn)

    groups: list[list[Unit]] = []
    current: list[Unit] = [units[0]]
    current_len = len(units[0][0])
    for idx in range(1, len(units)):
        unit = units[idx]
        similarity = 1.0
        if embeddings is not None:
            similarity = _cosine(embeddings[idx - 1], embeddings[idx])
        can_merge = (
            similarity >= threshold
            and current_len + 1 + len(unit[0]) <= max_chars
        )
        if can_merge:
            current.append(unit)
            current_len += 1 + len(unit[0])
        else:
            groups.append(current)
            current = [unit]
            current_len = len(unit[0])
    groups.append(current)

    # 合并过短片段（主题相近的短标题/尾句），同时保持不超过 max_chars。
    merged: list[list[Unit]] = []
    for group in groups:
        group_start = group[0][1]
        group_end = group[-1][2]
        group_len = group_end - group_start
        if merged:
            prev = merged[-1]
            prev_start = prev[0][1]
            prev_end = prev[-1][2]
            prev_len = prev_end - prev_start
            if (group_len < min_chars or prev_len < min_chars) and prev_len + 1 + group_len <= max_chars:
                prev.extend(group)
                continue
        merged.append(group)

    out: list[tuple[str, int]] = []
    for group in merged:
        start = group[0][1]
        end = group[-1][2]
        piece = text[start:end].strip()
        if piece:
            out.append((piece, start))
    return out
