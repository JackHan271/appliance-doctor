# -*- coding: utf-8 -*-
"""检索 IR 评估（P0-B08）。

金标集 `retrieval_gold.json` 的相关性标签由 `data/fault_codes/*.json` 的真实
故障码条目机械派生：每个相关文档带 `match_any` 子串（与 `ingest.py` 生成的
故障码分块文本前缀一致）与 `source` 来源定位，不使用模型生成标签。

当前 `app.rag.retrieve()` 返回文本列表；评估通过子串匹配把命中文本映射回
`doc_id` 后计算 Precision@K / Recall@K / MRR / NDCG@K。若外部服务不可用，
返回 `status="not_run"` 并给出原因，不编造指标。
"""
from __future__ import annotations

import json
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from .metrics import (
    mean_or_none,
    ndcg_at_k,
    precision_at_k,
    recall_at_k,
    reciprocal_rank,
)

GOLD_PATH = Path(__file__).resolve().parent / "retrieval_gold.json"
Retriever = Callable[[str, int], Sequence[str]]


def load_gold(path: Path = GOLD_PATH) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def match_doc_ids(hit_text: str, relevant_labels: Sequence[Mapping[str, Any]]) -> list[str]:
    """把检索返回的文本匹配回金标里的 doc_id（一个文本最多映射一个标签）。"""
    text = hit_text or ""
    matched: list[str] = []
    for label in relevant_labels:
        doc_id = str(label.get("doc_id", ""))
        if not doc_id or doc_id in matched:
            continue
        patterns = label.get("match_any") or []
        if any(str(p) and str(p) in text for p in patterns):
            matched.append(doc_id)
    return matched


def _live_retriever(query: str, top_k: int) -> list[str]:
    """真实检索入口（惰性 import，避免离线测试加载模型/连 Milvus）。"""
    from app.rag import retrieve

    return list(retrieve(query, top_k=top_k))


def evaluate_retrieval(
    gold: Mapping[str, Any],
    retriever: Retriever | None = None,
    *,
    k_values: Sequence[int] = (1, 3, 5),
) -> dict[str, Any]:
    """在检索金标集上计算 IR 指标。

    `retriever` 可注入；默认使用 `app.rag.retrieve`。调用/检索失败时返回
    `not_run`，不抛异常中断整套评估。
    """
    queries = list(gold.get("queries") or [])
    ks = sorted({int(k) for k in k_values if int(k) > 0})
    if not queries or not ks:
        return {"status": "not_run", "reason": "金标集为空或 K 配置无效", "metrics": None}
    fn = retriever or _live_retriever
    max_k = max(ks)
    precision_scores: dict[int, list[float]] = {k: [] for k in ks}
    recall_scores: dict[int, list[float]] = {k: [] for k in ks}
    ndcg_scores: dict[int, list[float]] = {k: [] for k in ks}
    rr_scores: list[float] = []
    per_query: list[dict[str, Any]] = []

    try:
        for item in queries:
            query = str(item["query"])
            relevant_labels = list(item.get("relevant") or [])
            relevance = {
                str(label["doc_id"]): float(label.get("relevance", 1.0))
                for label in relevant_labels
            }
            hits = list(fn(query, max_k))
            ranked_ids: list[str] = []
            for hit in hits:
                for doc_id in match_doc_ids(str(hit), relevant_labels):
                    if doc_id not in ranked_ids:
                        ranked_ids.append(doc_id)
            row: dict[str, Any] = {
                "id": item.get("id"),
                "query": query,
                "retrieved_count": len(hits),
                "ranked_doc_ids": ranked_ids,
                "relevant_doc_ids": list(relevance.keys()),
            }
            for k in ks:
                p = precision_at_k(ranked_ids, relevance, k)
                r = recall_at_k(ranked_ids, relevance, k)
                n = ndcg_at_k(ranked_ids, relevance, k)
                precision_scores[k].append(p)
                recall_scores[k].append(r)
                ndcg_scores[k].append(n)
                row[f"precision@{k}"] = round(p, 6)
                row[f"recall@{k}"] = round(r, 6)
                row[f"ndcg@{k}"] = round(n, 6)
            rr = reciprocal_rank(ranked_ids, relevance)
            rr_scores.append(rr)
            row["rr"] = round(rr, 6)
            per_query.append(row)
    except Exception as exc:  # noqa: BLE001 - 评估不应被检索依赖故障打断
        return {
            "status": "not_run",
            "reason": f"{type(exc).__name__}: {exc}"[:300],
            "gold_version": gold.get("version"),
            "gold_query_count": len(queries),
            "k_values": ks,
            "metrics": None,
        }

    metrics: dict[str, Any] = {"mrr": round(mean_or_none(rr_scores) or 0.0, 6)}
    for k in ks:
        metrics[f"precision@{k}"] = round(mean_or_none(precision_scores[k]) or 0.0, 6)
        metrics[f"recall@{k}"] = round(mean_or_none(recall_scores[k]) or 0.0, 6)
        metrics[f"ndcg@{k}"] = round(mean_or_none(ndcg_scores[k]) or 0.0, 6)

    return {
        "status": "ok",
        "method": "substring_match_on_retrieved_text",
        "gold_name": gold.get("name"),
        "gold_version": gold.get("version"),
        "gold_query_count": len(queries),
        "k_values": ks,
        "metrics": metrics,
        "per_query": per_query,
    }
