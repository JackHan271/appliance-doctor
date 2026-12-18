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

from . import cache, index_ops, query_expansion
from .bm25 import BM25, rrf, rrf_weighted
from .citations import infer_source, make_hit, normalize_hit
from .config import settings
from .embedding import embed_texts
from .observability import span
from .query_expansion import (
    dedupe_queries,
    estimate_top1_confidence,
    expand_synonym_queries,
    generate_multi_query_variants,
)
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
    """缓存键：包含索引快照与查询扩展/Multi-Query 配置，配置或索引切换后不复用旧结果。"""
    feature_config = (
        bool(settings.rag_synonym_expansion_enabled),
        int(settings.rag_synonym_max_expansions),
        bool(settings.rag_multi_query_enabled),
        int(settings.rag_multi_query_count),
        round(float(settings.rag_multi_query_confidence_threshold), 4),
        query_expansion.QUERY_EXPANSION_PROMPT_VERSION,
    )
    base = (query, top_k, settings.rag_mode, SOURCES, *feature_config)
    if snap.version is None:
        return cache.make_generic_key("rag", "hits_v3", *base)
    return cache.make_generic_key(
        "rag",
        "hits_v3",
        *base,
        snap.version,
        snap.collection_for("fault_code"),
        snap.collection_for("manual"),
    )


def _collect_variant_candidates(
    query: str, n: int
) -> tuple[list[str], dict[str, dict[str, Any]], dict[str, Any]]:
    """单条查询的候选召回（不重排）：双库稠密+BM25 → 库内 RRF → 配额+加权跨库 RRF。"""
    try:
        vec = embed_texts([query])[0]
    except Exception:
        vec = None  # 稠密路不可用，后面只用稀疏路

    per_source: dict[str, list[str]] = {}
    all_hits: dict[str, dict[str, Any]] = {}
    detail: dict[str, Any] = {}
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

    quota = settings.rag_quota
    weights = settings.rag_weights
    merged: list[str] = []
    for source in SOURCES:
        cap = int(quota.get(source, 10))
        merged.extend(per_source[source][:cap])

    cross = rrf_weighted(
        [(per_source[s], float(weights.get(s, 1.0))) for s in SOURCES if per_source[s]]
    )
    rank = {doc: i for i, doc in enumerate(cross)}
    merged = sorted(dict.fromkeys(merged), key=lambda d: rank.get(d, 10 ** 9))
    return merged, all_hits, detail


def _fuse_rankings(rankings: list[list[str]]) -> list[str]:
    """多查询/多路 RRF 融合（沿用现有 rrf_weighted；单路保持原序）。"""
    non_empty = [ranking for ranking in rankings if ranking]
    if not non_empty:
        return []
    if len(non_empty) == 1:
        return list(non_empty[0])
    return rrf_weighted([(ranking, 1.0) for ranking in non_empty])


def _build_hits(
    query: str,
    ranked_candidates: list[str],
    all_hits: dict[str, dict[str, Any]],
    top_k: int,
) -> tuple[list[dict[str, Any]], int, int]:
    """候选截断 + Cross-Encoder 精排 + 生成结构化命中。"""
    candidates = ranked_candidates[: settings.rerank_candidates]
    out = rerank(query, candidates, top_k) if candidates else []
    hits: list[dict[str, Any]] = []
    for position, text in enumerate(out, start=1):
        hit = dict(all_hits.get(text) or make_hit(infer_source(text), text))
        hit["text"] = text
        hit["rank"] = position
        if not hit.get("score"):
            hit["score"] = round(1.0 / position, 6)
        hits.append(hit)
    return hits, len(candidates), len(out)


def _merge_counts(target: dict[str, Any], source: dict[str, Any]) -> None:
    for key, value in source.items():
        target[key] = target.get(key, 0) + int(value)


def retrieve_hits(query: str, top_k: int = 3) -> list[dict[str, Any]]:
    """结构化检索入口：返回带 doc_id/source/title/page/score/snippet 的命中列表。

    基础链路：双库稠密+BM25 → 库内 RRF → 配额+加权跨库 RRF → Cross-Encoder 重排。
    扩展链路：
      - 同义词/口语扩展：命中原查询中的口语触发词时追加规范检索词，各变体分别召回后 RRF 融合；
      - Multi-Query + RAG-Fusion：仅当基础 top1 置信度低于阈值时调用轻量 LLM 生成 2–4 个
        查询变体，分别召回后再与原查询一起 RRF 融合，再由 Cross-Encoder 一次性精排。
    缓存键带索引版本与扩展配置，切换版本/开关不会复用旧结果。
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
    out_hits: list[dict[str, Any]] = []

    with index_ops.bind_snapshot(snap), span(
        "rag.retrieve",
        "tool",
        input_preview=query,
        mode=settings.rag_mode,
        sources="+".join(SOURCES),
        index_version=snap.version or "legacy",
    ) as s:
        synonym_queries = (
            expand_synonym_queries(query, max_expansions=settings.rag_synonym_max_expansions)
            if settings.rag_synonym_expansion_enabled
            else []
        )
        queries = [query] + dedupe_queries(synonym_queries, existing=[query])

        rankings: list[list[str]] = []
        all_hits: dict[str, dict[str, Any]] = {}
        detail: dict[str, Any] = {}
        for variant in queries:
            ranked, variant_hits, variant_detail = _collect_variant_candidates(variant, n)
            rankings.append(ranked)
            for text, hit in variant_hits.items():
                _remember_hit(all_hits, text, hit)
            _merge_counts(detail, variant_detail)

        fused = _fuse_rankings(rankings)
        out_hits, candidate_count, _ = _build_hits(query, fused, all_hits, top_k)

        top1_confidence: float | None = None
        multi_query_used = False
        multi_query_queries: list[str] = []
        if settings.rag_multi_query_enabled and out_hits:
            top1_confidence = estimate_top1_confidence(query, out_hits[0])
            if top1_confidence < settings.rag_multi_query_confidence_threshold:
                raw_variants = generate_multi_query_variants(
                    query, count=settings.rag_multi_query_count
                )
                multi_query_queries = dedupe_queries(raw_variants, existing=queries)[
                    : settings.rag_multi_query_count
                ]
                if multi_query_queries:
                    multi_query_used = True
                    for variant in multi_query_queries:
                        ranked, variant_hits, variant_detail = _collect_variant_candidates(variant, n)
                        rankings.append(ranked)
                        for text, hit in variant_hits.items():
                            _remember_hit(all_hits, text, hit)
                        _merge_counts(detail, variant_detail)
                    fused = _fuse_rankings(rankings)
                    out_hits, candidate_count, _ = _build_hits(query, fused, all_hits, top_k)

        detail.update(
            candidates=candidate_count,
            returned=len(out_hits),
            queries_used=queries + multi_query_queries,
            synonym_queries=synonym_queries,
            multi_query_used=multi_query_used,
            multi_query_queries=multi_query_queries,
            top1_confidence=top1_confidence,
        )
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
