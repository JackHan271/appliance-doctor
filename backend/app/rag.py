# -*- coding: utf-8 -*-
"""RAG 检索：双库混合检索（稠密 + BM25）+ 加权 RRF + Cross-Encoder 重排。

链路（设计要点）：

    query
      ├─ 故障码库（结构化、高置信）
      │    ├─ 稠密：embedding → Milvus(fault_codes)
      │    └─ 稀疏：BM25 over 故障码语料
      └─ 手册库（非结构化、补充）
           ├─ 稠密：embedding → Milvus(manual_chunks)
           └─ 稀疏：BM25 over 手册语料
                ↓
        ①每库按配额保底取候选（故障码12席 + 手册8席）
        ②加权 RRF 定序（故障码权重1.5 > 手册1.0）
                ↓
        Cross-Encoder 精排 → Top-K
                ↓
        交给 LLM

【为什么分库 + 配额 + 加权（真实踩坑 + 迭代）】
初版把故障码和手册混在同一个 collection 里检索，实测发现：
**23 条故障码被 85 条手册完全淹没**——手册片段更长、对查询词的重复更多，
稠密和稀疏两路都把手册排在前面。更致命的是，融合后前 20 名全是手册，
送到重排器时**故障码已经被切掉了**，重排器根本看不到它们。

改成双库后先试了纯加权，又发现**矫枉过正**：权重 1.5 时前 20 名全是故障码，
手册一条进不去——那"冰箱有异味怎么办"这类**没有故障码的查询**就会失衡。

最终方案是**配额 + 加权**两条腿：
  · 配额保证两类知识都能进重排器（不被对方挤掉）；
  · 加权让更权威的故障码在定序时靠前。
最终由 Cross-Encoder 按真实相关性裁决——**不靠人工规则决定谁赢**。

【健壮性】任一步失败都优雅降级：
稠密挂→只用稀疏；BM25 不可用→只用稠密；重排挂→用融合顺序。
检索链路不能因为某个可选环节挂掉而整体不可用。
"""
from __future__ import annotations

from typing import Any

from . import cache, index_ops
from .bm25 import BM25, rrf, rrf_weighted
from .citations import infer_source, make_hit, normalize_hit
from .config import settings
from .embedding import embed_texts
from .observability import span
from .rerank import rerank
from .vectordb import all_texts, search

# 参与检索的知识源（与 vectordb.COLLECTIONS 对应）
SOURCES = ("fault_code", "manual")

# BM25 缓存按物理 collection 隔离：切换索引版本后旧版本缓存不混用，也不会误用新数据
_bm25: dict[str, BM25] = {}
_bm25_tried: set[str] = set()


def _resolve_source_collection(source: str) -> str:
    snap = index_ops.current_snapshot()
    if snap is not None:
        return snap.collection_for(source)
    return index_ops.active_snapshot().collection_for(source)


def _get_bm25(source: str) -> BM25 | None:
    """惰性构建某个知识源的 BM25 索引（按当前快照的 collection 维度缓存）。"""
    cache_key = f"{source}:{_resolve_source_collection(source)}"
    if cache_key in _bm25:
        return _bm25[cache_key]
    if cache_key in _bm25_tried:
        return None
    _bm25_tried.add(cache_key)
    try:
        texts = all_texts(source)
        if texts:
            _bm25[cache_key] = BM25(texts)
    except Exception:
        pass
    return _bm25.get(cache_key)


def _remember_hit(store: dict[str, dict[str, Any]], text: str, hit: dict[str, Any]) -> None:
    """同一文本优先保留带完整元数据的命中（dense 优先于 fallback）。"""
    existing = store.get(text)
    if existing is None:
        store[text] = hit
        return
    existing_fallback = bool(existing.get("metadata_fallback", True))
    new_fallback = bool(hit.get("metadata_fallback", True))
    if existing_fallback and not new_fallback:
        store[text] = hit


def _recall_one_hits(
    query: str, source: str, vec, n: int
) -> tuple[list[str], list[str], dict[str, dict[str, Any]]]:
    """对单个知识源做稠密 + 稀疏召回，返回 (dense_texts, sparse_texts, text→hit)。"""
    dense: list[str] = []
    hits: dict[str, dict[str, Any]] = {}
    if vec is not None:
        try:
            for raw in search(source, vec, top_k=n):
                hit = normalize_hit(raw, source=source)
                if hit is None:
                    continue
                text = hit["text"]
                dense.append(text)
                _remember_hit(hits, text, hit)
        except Exception:
            dense = []

    sparse: list[str] = []
    bm = _get_bm25(source)
    if bm is not None:
        for idx, score in bm.search(query, top_k=n):
            if idx < 0 or idx >= len(bm.corpus):
                continue
            text = bm.corpus[idx]
            sparse.append(text)
            fallback = make_hit(source, text, score=float(score))
            _remember_hit(hits, text, fallback)

    return dense, sparse, hits


def _recall_one(query: str, source: str, vec, n: int) -> tuple[list[str], list[str]]:
    """兼容旧调用：只返回 (dense_texts, sparse_texts)。"""
    dense, sparse, _ = _recall_one_hits(query, source, vec, n)
    return dense, sparse


def _retrieval_cache_key(query: str, top_k: int, snap: index_ops.IndexSnapshot) -> str:
    """缓存键：旧集合/无 active 版本时保持 hits_v1 兼容；版本化索引带版本隔离。"""
    if snap.version is None:
        return cache.make_generic_key("rag", "hits_v1", query, top_k, settings.rag_mode, SOURCES)
    return cache.make_generic_key(
        "rag",
        "hits_v2",
        query,
        top_k,
        settings.rag_mode,
        SOURCES,
        snap.version,
        snap.collection_for("fault_code"),
        snap.collection_for("manual"),
    )


def retrieve_hits(query: str, top_k: int = 3) -> list[dict[str, Any]]:
    """结构化检索入口：返回带 doc_id/source/title/page/score/snippet 的命中列表。

    链路与 `retrieve` 完全一致（双库稠密+BM25 → 库内 RRF → 配额+加权跨库 RRF → 重排），
    只是额外保留来源元数据；缓存键带索引版本/集合快照，切换版本不会复用旧结果。
    """
    if not query:
        return []

    # 请求开始时固定索引快照：蓝绿切换只影响后续请求，进行中的查询继续使用旧版本
    snap = index_ops.active_snapshot()
    ck = _retrieval_cache_key(query, top_k, snap)
    cached = cache.get_json(ck)
    if isinstance(cached, list) and all(isinstance(item, dict) for item in cached):
        return cached  # type: ignore[return-value]

    n = settings.rag_recall_n
    weights = settings.rag_weights
    quota = settings.rag_quota
    out_hits: list[dict[str, Any]] = []

    with index_ops.bind_snapshot(snap), span(
        "rag.retrieve",
        "tool",
        input_preview=query,
        mode=settings.rag_mode,
        sources="+".join(SOURCES),
        index_version=snap.version or "legacy",
    ) as s:
        try:
            vec = embed_texts([query])[0]
        except Exception:
            vec = None  # 稠密路不可用，后面只用稀疏路

        # 1) 每个知识库各自融合（库内：稠密 + 稀疏 → RRF）
        per_source: dict[str, list[str]] = {}
        all_hits: dict[str, dict[str, Any]] = {}
        detail: dict = {}
        for source in SOURCES:
            dense, sparse, source_hits = _recall_one_hits(query, source, vec, n)
            detail[f"{source}_dense"] = len(dense)
            detail[f"{source}_sparse"] = len(sparse)
            for text, hit in source_hits.items():
                _remember_hit(all_hits, text, hit)
            rankings = [r for r in (dense, sparse) if r]
            if len(rankings) > 1:
                per_source[source] = rrf(rankings)
            elif rankings:
                per_source[source] = rankings[0]
            else:
                per_source[source] = []

        # 2) 每库按配额**保底**取候选 —— 保证两类知识都能进重排器
        merged: list[str] = []
        for source in SOURCES:
            cap = int(quota.get(source, 10))
            merged.extend(per_source[source][:cap])

        # 3) 用加权 RRF 给合并候选定序（跨库）：
        #    故障码权威度更高 → 同样进候选时排前面，截断时也优先保留
        cross = rrf_weighted(
            [(per_source[s], float(weights.get(s, 1.0))) for s in SOURCES if per_source[s]]
        )
        rank = {doc: i for i, doc in enumerate(cross)}
        merged = sorted(dict.fromkeys(merged), key=lambda d: rank.get(d, 10 ** 9))

        # 4) Cross-Encoder 精排 —— 最终由它按真实相关性裁决
        candidates = merged[: settings.rerank_candidates]
        out = rerank(query, candidates, top_k) if candidates else []

        for position, text in enumerate(out, start=1):
            hit = dict(all_hits.get(text) or make_hit(infer_source(text), text))
            hit["text"] = text
            hit["rank"] = position
            if not hit.get("score"):
                hit["score"] = round(1.0 / position, 6)
            out_hits.append(hit)

        detail.update(candidates=len(candidates), returned=len(out_hits))
        s.meta.update(**detail)

    cache.set_json(ck, out_hits)
    return out_hits


def retrieve(query: str, top_k: int = 3) -> list[str]:
    """兼容入口：返回与 query 最相关的文本片段列表（可能为空列表）。

    内部复用 `retrieve_hits`，保证文本顺序/内容与旧行为一致；需要来源信息时用 `retrieve_hits`。
    """
    return [str(hit.get("text") or "") for hit in retrieve_hits(query, top_k=top_k)]


def reset_indexes() -> None:
    """清空进程内 BM25 索引与检索缓存（重新灌库后调用，避免继续用旧语料）。

    只清理 `rag` 命名空间缓存，不触碰 checkpoint / 其他缓存（P0-B02 隔离保证）。
    """
    _bm25.clear()
    _bm25_tried.clear()
    cache.invalidate("rag")


def refresh_indexes_safe() -> dict:
    """安全刷新：重读 active 版本指针 + 清空 BM25 + 仅失效 rag 缓存。"""
    state = index_ops.load_index_state()
    active = index_ops.active_snapshot(state)
    reset_indexes()
    return {
        "active_version": active.version,
        "collections": active.collections if active.version else {},
        "using_legacy_collections": not bool(active.version),
    }
