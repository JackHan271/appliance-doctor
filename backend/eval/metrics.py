# -*- coding: utf-8 -*-
"""评估指标纯函数（P0-B08）。

全部离线、无外部依赖，方便单测与复用于 IR / Judge / 运行时统计：
- 检索层：Precision@K、Recall@K、MRR、NDCG@K（支持分级相关性）
- 运行时：P50/P95/均值延迟、token、费用汇总
"""
from __future__ import annotations

import math
import random
from collections.abc import Iterable, Mapping, Sequence
from statistics import NormalDist
from typing import Any

RelevantInput = Mapping[str, float] | Iterable[str]

DEFAULT_BOOTSTRAP_SEED = 20261216
DEFAULT_BOOTSTRAP_ROUNDS = 1000


def _relevance_map(relevant: RelevantInput) -> dict[str, float]:
    """把相关文档输入统一成 {doc_id: 相关性等级}；等级必须为正数。"""
    if isinstance(relevant, Mapping):
        out: dict[str, float] = {}
        for doc_id, grade in relevant.items():
            try:
                value = float(grade)
            except (TypeError, ValueError):
                continue
            if math.isfinite(value) and value > 0:
                out[str(doc_id)] = value
        return out
    return {str(doc_id): 1.0 for doc_id in relevant}


def _top_k(ranked: Sequence[str], k: int) -> list[str]:
    if k <= 0:
        return []
    return [str(doc_id) for doc_id in list(ranked)[:k]]


def precision_at_k(ranked: Sequence[str], relevant: RelevantInput, k: int) -> float:
    """Precision@K = 前 K 个结果中相关文档数 / K（不足 K 个按 K 计）。"""
    if k <= 0:
        return 0.0
    rel = _relevance_map(relevant)
    if not rel:
        return 0.0
    hits = sum(1 for doc_id in _top_k(ranked, k) if doc_id in rel)
    return hits / k


def recall_at_k(ranked: Sequence[str], relevant: RelevantInput, k: int) -> float:
    """Recall@K = 前 K 个结果命中的相关文档数 / 全部相关文档数。"""
    rel = _relevance_map(relevant)
    if not rel or k <= 0:
        return 0.0
    hits = sum(1 for doc_id in _top_k(ranked, k) if doc_id in rel)
    return hits / len(rel)


def reciprocal_rank(ranked: Sequence[str], relevant: RelevantInput) -> float:
    """第一个相关文档排名倒数；无命中返回 0。"""
    rel = _relevance_map(relevant)
    if not rel:
        return 0.0
    for index, doc_id in enumerate(ranked, start=1):
        if str(doc_id) in rel:
            return 1.0 / index
    return 0.0


def mrr(ranked_lists: Sequence[Sequence[str]], relevants: Sequence[RelevantInput]) -> float:
    """Mean Reciprocal Rank（多查询汇总）。"""
    if not ranked_lists or len(ranked_lists) != len(relevants):
        return 0.0
    scores = [reciprocal_rank(ranked, rel) for ranked, rel in zip(ranked_lists, relevants, strict=True)]
    return sum(scores) / len(scores)


def ndcg_at_k(ranked: Sequence[str], relevant: RelevantInput, k: int) -> float:
    """NDCG@K（分级相关性，增益 2^rel - 1）。"""
    rel = _relevance_map(relevant)
    if not rel or k <= 0:
        return 0.0
    top = _top_k(ranked, k)
    dcg = 0.0
    for index, doc_id in enumerate(top, start=1):
        grade = rel.get(doc_id, 0.0)
        if grade > 0:
            dcg += (2.0**grade - 1.0) / math.log2(index + 1)
    ideal_grades = sorted(rel.values(), reverse=True)[:k]
    idcg = sum((2.0**grade - 1.0) / math.log2(index + 1) for index, grade in enumerate(ideal_grades, start=1))
    return dcg / idcg if idcg > 0 else 0.0


def mean_or_none(values: Iterable[float]) -> float | None:
    """有效数值的均值；空输入返回 None（JSON 中可区分“未测量”与 0）。"""
    nums = [float(v) for v in values if isinstance(v, (int, float)) and math.isfinite(float(v))]
    return sum(nums) / len(nums) if nums else None


def wilson_interval(
    successes: int,
    total: int,
    confidence: float = 0.95,
) -> tuple[float, float] | None:
    """二项比例的 Wilson 置信区间；total<=0 返回 None，非法计数/置信度抛 ValueError。"""
    if total <= 0:
        return None
    if successes < 0 or successes > total:
        raise ValueError("successes must be between 0 and total")
    if not (0.0 < confidence < 1.0):
        raise ValueError("confidence must be in (0, 1)")
    z = NormalDist().inv_cdf(1.0 - (1.0 - confidence) / 2.0)
    p = successes / total
    z2 = z * z
    denom = 1.0 + z2 / total
    center = (p + z2 / (2.0 * total)) / denom
    margin = z * math.sqrt((p * (1.0 - p) + z2 / (4.0 * total)) / total) / denom
    return max(0.0, center - margin), min(1.0, center + margin)


def proportion_ci_block(
    successes: int,
    total: int,
    confidence: float = 0.95,
) -> dict[str, Any]:
    """把 Wilson 区间包装成报告友好的字段；空样本时 low/high 为 None。"""
    bounds = wilson_interval(successes, total, confidence)
    return {
        "successes": successes,
        "total": total,
        "confidence": confidence,
        "low": round(bounds[0], 6) if bounds else None,
        "high": round(bounds[1], 6) if bounds else None,
        "method": "wilson",
    }


def percentile(values: Sequence[float], p: float) -> float | None:
    """线性插值分位数；p 取 0..1（如 0.5 / 0.95）。空输入返回 None。"""
    nums = sorted(float(v) for v in values if isinstance(v, (int, float)) and math.isfinite(float(v)))
    if not nums:
        return None
    p = min(1.0, max(0.0, float(p)))
    pos = (len(nums) - 1) * p
    low = int(math.floor(pos))
    high = int(math.ceil(pos))
    if low == high:
        return nums[low]
    weight = pos - low
    return nums[low] * (1.0 - weight) + nums[high] * weight


def bootstrap_mean_ci(
    values: Sequence[float],
    confidence: float = 0.95,
    n_boot: int = DEFAULT_BOOTSTRAP_ROUNDS,
    seed: int = DEFAULT_BOOTSTRAP_SEED,
) -> tuple[float, float] | None:
    """均值的 bootstrap 百分位置信区间（有放回重采样，固定 seed 可复现）。

    空输入返回 None；非法参数抛 ValueError。
    """
    nums = [float(v) for v in values if isinstance(v, (int, float)) and math.isfinite(float(v))]
    if not nums:
        return None
    if n_boot <= 0:
        raise ValueError("n_boot must be positive")
    if not (0.0 < confidence < 1.0):
        raise ValueError("confidence must be in (0, 1)")
    rng = random.Random(seed)
    n = len(nums)
    means = [sum(nums[rng.randrange(n)] for _ in range(n)) / n for _ in range(n_boot)]
    alpha = (1.0 - confidence) / 2.0
    low = percentile(means, alpha)
    high = percentile(means, 1.0 - alpha)
    assert low is not None and high is not None
    return low, high


def mean_ci_block(
    values: Sequence[float],
    confidence: float = 0.95,
    n_boot: int = DEFAULT_BOOTSTRAP_ROUNDS,
    seed: int = DEFAULT_BOOTSTRAP_SEED,
) -> dict[str, Any] | None:
    """连续指标均值的 bootstrap 置信区间报告块；空样本返回 None。"""
    bounds = bootstrap_mean_ci(values, confidence=confidence, n_boot=n_boot, seed=seed)
    if bounds is None:
        return None
    return {
        "confidence": confidence,
        "low": round(bounds[0], 6),
        "high": round(bounds[1], 6),
        "method": "bootstrap_percentile",
        "n_boot": n_boot,
        "seed": seed,
    }


def pass_pow_k(rows_by_case: Sequence[Sequence[bool]]) -> dict[str, Any]:
    """pass^k：每个用例重复跑 k 次，只有 k 次全部通过才记该用例通过。

    参数 rows_by_case：外层为用例，内层为该用例 k 次独立运行的布尔结果。
    pass^k = 全部 k 次通过的用例数 / 用例总数；另给出每次运行的通过率与跨次方差。
    """
    if not rows_by_case:
        return {
            "k": 0,
            "cases": 0,
            "passed": 0,
            "pass_pow_k": None,
            "trial_pass_rates": [],
            "trial_variance": None,
        }
    k = len(rows_by_case[0])
    if k <= 0 or any(len(row) != k for row in rows_by_case):
        raise ValueError("every case row must have the same positive number of trials")
    total = len(rows_by_case)
    passed = sum(1 for row in rows_by_case if all(bool(x) for x in row))
    trial_rates = [
        round(sum(1 for row in rows_by_case if bool(row[j])) / total, 6)
        for j in range(k)
    ]
    mean_rate = sum(trial_rates) / k
    variance = sum((rate - mean_rate) ** 2 for rate in trial_rates) / k
    return {
        "k": k,
        "cases": total,
        "passed": passed,
        "pass_pow_k": round(passed / total, 6),
        "trial_pass_rates": trial_rates,
        "trial_variance": round(variance, 9),
    }


def summarize_runtime(rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """从逐用例行汇总延迟 / token / 费用（缺失字段不计入，返回 None 而非 0）。"""
    latencies = [
        float(r["latency_ms"])
        for r in rows
        if isinstance(r.get("latency_ms"), (int, float))
    ]
    costs = [
        float(r["cost_yuan"])
        for r in rows
        if isinstance(r.get("cost_yuan"), (int, float))
    ]
    tokens = [
        float(r["tokens"])
        for r in rows
        if isinstance(r.get("tokens"), (int, float))
    ]
    return {
        "rows": len(rows),
        "latency_ms": {
            "p50": percentile(latencies, 0.50),
            "p95": percentile(latencies, 0.95),
            "mean": mean_or_none(latencies),
            "mean_ci95": mean_ci_block(latencies),
            "count": len(latencies),
        },
        "cost_yuan": {
            "total": sum(costs) if costs else None,
            "mean": mean_or_none(costs),
            "mean_ci95": mean_ci_block(costs),
            "count": len(costs),
        },
        "tokens": {
            "total": int(sum(tokens)) if tokens else None,
            "mean": mean_or_none(tokens),
            "mean_ci95": mean_ci_block(tokens),
            "count": len(tokens),
        },
    }
