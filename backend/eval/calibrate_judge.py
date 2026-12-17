# -*- coding: utf-8 -*-
"""Judge 人工校准脚本与状态判定（P0-B09）。

原则：
- 参考样本的 `human_score` 默认为 null，**不伪造人工评分**；
- 未完成人工标注 / 样本不足时明确返回 `not_calibrated` 或 `pending_human_labels`；
- 人工标注达到要求后，调用 Judge 评分并计算 Spearman / Pearson / MAE / 一致性；
- 只有样本数、标注数、可评分条数都达标且 Spearman >= 阈值，才标记 `calibrated`。
"""
from __future__ import annotations

import argparse
import json
import math
import os
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from .judge import judge_answer

EVAL_DIR = Path(__file__).resolve().parent
SAMPLES_PATH = EVAL_DIR / "judge_calibration_samples.json"
DEFAULT_MIN_LABELS = 30
DEFAULT_SPEARMAN_THRESHOLD = 0.7
MIN_REFERENCE_SAMPLES = 30

LLMCallable = Callable[..., str]


def load_samples(path: Path = SAMPLES_PATH) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def _is_finite_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(float(value))


def validate_samples(data: Mapping[str, Any]) -> list[str]:
    """校验校准样本文件结构与数量；返回错误列表（空列表表示通过）。"""
    errors: list[str] = []
    samples = data.get("samples")
    if not isinstance(samples, list):
        return ["samples 必须是数组"]
    if len(samples) < MIN_REFERENCE_SAMPLES:
        errors.append(f"参考样本不足：{len(samples)} < {MIN_REFERENCE_SAMPLES}")
    seen_ids: set[str] = set()
    seen_cases: set[str] = set()
    for index, item in enumerate(samples):
        if not isinstance(item, Mapping):
            errors.append(f"samples[{index}] 必须是对象")
            continue
        sid = item.get("sample_id")
        if not isinstance(sid, str) or not sid.strip():
            errors.append(f"samples[{index}].sample_id 缺失")
        elif sid in seen_ids:
            errors.append(f"sample_id 重复：{sid}")
        else:
            seen_ids.add(sid)
        cid = item.get("case_id")
        if not isinstance(cid, str) or not cid.strip():
            errors.append(f"samples[{index}].case_id 缺失")
        elif cid in seen_cases:
            errors.append(f"case_id 重复：{cid}")
        else:
            seen_cases.add(cid)
        for key in ("question", "answer"):
            if not isinstance(item.get(key), str) or not item[key].strip():
                errors.append(f"{sid or index}: {key} 不能为空")
        contexts = item.get("contexts")
        if not isinstance(contexts, list) or not all(isinstance(c, str) for c in contexts):
            errors.append(f"{sid or index}: contexts 必须是字符串数组")
        score = item.get("human_score")
        if score is not None:
            if not _is_finite_number(score) or not (0.0 <= float(score) <= 1.0):
                errors.append(f"{sid or index}: human_score 必须是 null 或 0~1 的有限数值")
    return errors


def calibration_status(samples_path: Path = SAMPLES_PATH) -> dict[str, Any]:
    """不调用 LLM 的轻量状态，用于写入评估报告 meta。"""
    base: dict[str, Any] = {
        "status": "not_calibrated",
        "human_calibrated": False,
        "samples_total": 0,
        "labeled_samples": 0,
        "min_labels_required": DEFAULT_MIN_LABELS,
        "spearman_threshold": DEFAULT_SPEARMAN_THRESHOLD,
        "reason": "",
    }
    try:
        data = load_samples(samples_path)
    except Exception as exc:  # noqa: BLE001 - 状态端点不因文件问题崩溃
        base["reason"] = f"校准样本无法读取：{type(exc).__name__}: {exc}"[:200]
        return base
    raw_samples = data.get("samples")
    samples: list[Mapping[str, Any]] = (
        [s for s in raw_samples if isinstance(s, Mapping)] if isinstance(raw_samples, list) else []
    )
    errors = validate_samples(data)
    base["samples_total"] = len(samples)
    labeled = sum(1 for s in samples if s.get("human_score") is not None)
    base["labeled_samples"] = labeled
    base["min_labels_required"] = int(data.get("min_labels_for_calibration", DEFAULT_MIN_LABELS))
    base["spearman_threshold"] = float(data.get("spearman_threshold", DEFAULT_SPEARMAN_THRESHOLD))
    if errors:
        base["status"] = "not_calibrated"
        base["reason"] = "；".join(errors[:3])
    elif labeled == 0:
        base["status"] = "pending_human_labels"
        base["reason"] = "参考样本的 human_score 全为 null（人工标注未完成），不得声称已校准"
    elif labeled < base["min_labels_required"]:
        base["status"] = "not_calibrated"
        base["reason"] = f"仅 {labeled}/{len(samples)} 条已人工评分，至少需要 {base['min_labels_required']} 条"
    else:
        base["status"] = "pending_judge_run"
        base["reason"] = "已有人工评分，需运行 eval.calibrate_judge 才能判定是否达到校准阈值"
    return base


def _average_ranks(values: Sequence[float]) -> list[float]:
    """平均秩（处理并列）；返回与输入等长的秩列表（1 起始）。"""
    order = sorted(range(len(values)), key=lambda i: values[i])
    ranks = [0.0] * len(values)
    i = 0
    while i < len(order):
        j = i
        while j + 1 < len(order) and values[order[j + 1]] == values[order[i]]:
            j += 1
        avg_rank = (i + j) / 2.0 + 1.0
        for k in range(i, j + 1):
            ranks[order[k]] = avg_rank
        i = j + 1
    return ranks


def pearson(xs: Sequence[float], ys: Sequence[float]) -> float | None:
    if len(xs) != len(ys) or len(xs) < 2:
        return None
    mx = sum(xs) / len(xs)
    my = sum(ys) / len(ys)
    num = sum((x - mx) * (y - my) for x, y in zip(xs, ys, strict=True))
    dx = math.sqrt(sum((x - mx) ** 2 for x in xs))
    dy = math.sqrt(sum((y - my) ** 2 for y in ys))
    if dx == 0.0 or dy == 0.0:
        return None
    return max(-1.0, min(1.0, num / (dx * dy)))


def spearman(xs: Sequence[float], ys: Sequence[float]) -> float | None:
    if len(xs) != len(ys) or len(xs) < 2:
        return None
    return pearson(_average_ranks(xs), _average_ranks(ys))


def _judge_faithfulness(sample: Mapping[str, Any], llm_fn: LLMCallable | None) -> dict[str, Any]:
    result = judge_answer(
        question=str(sample.get("question") or ""),
        answer=str(sample.get("answer") or ""),
        contexts=[str(c) for c in (sample.get("contexts") or [])],
        citations=sample.get("citations") if isinstance(sample.get("citations"), list) else None,
        llm_fn=llm_fn,
    )
    block = result.get("faithfulness") or {}
    score = block.get("score") if block.get("status") == "ok" else None
    return {
        "status": result.get("status"),
        "judge_score": score,
        "error": result.get("error"),
    }


def calibrate_from_data(
    data: Mapping[str, Any],
    *,
    llm_fn: LLMCallable | None = None,
    spearman_threshold: float = DEFAULT_SPEARMAN_THRESHOLD,
    min_labels: int = DEFAULT_MIN_LABELS,
) -> dict[str, Any]:
    """在给定样本数据上执行校准；未标注时不调用 LLM。"""
    errors = validate_samples(data)
    samples = [s for s in data.get("samples", []) if isinstance(s, Mapping)]
    labeled = [s for s in samples if _is_finite_number(s.get("human_score"))]
    base: dict[str, Any] = {
        "status": "not_calibrated",
        "human_calibrated": False,
        "samples_total": len(samples),
        "labeled_samples": len(labeled),
        "scored_samples": 0,
        "min_labels_required": min_labels,
        "spearman_threshold": spearman_threshold,
        "spearman": None,
        "pearson": None,
        "mae": None,
        "agreement_within_0_1": None,
        "judge_model": os.getenv("JUDGE_MODEL", "default:app.llm.chat"),
        "parse_failed": 0,
        "errors": errors,
        "reason": "",
        "per_sample": [],
    }
    if errors:
        base["reason"] = "；".join(errors[:5])
        return base
    if len(labeled) < min_labels:
        base["reason"] = f"仅 {len(labeled)}/{len(samples)} 条已人工评分，至少需要 {min_labels} 条；未调用 Judge"
        return base

    pairs: list[tuple[float, float]] = []
    parse_failed = 0
    per_sample: list[dict[str, Any]] = []
    for sample in labeled:
        judged = _judge_faithfulness(sample, llm_fn)
        if judged["judge_score"] is None:
            parse_failed += 1
            per_sample.append({
                "sample_id": sample.get("sample_id"),
                "human_score": float(sample["human_score"]),
                "judge_score": None,
                "status": judged["status"],
                "error": judged["error"],
            })
            continue
        human = float(sample["human_score"])
        judge_score = float(judged["judge_score"])
        pairs.append((human, judge_score))
        per_sample.append({
            "sample_id": sample.get("sample_id"),
            "human_score": human,
            "judge_score": judge_score,
            "status": "ok",
            "error": None,
        })

    base["parse_failed"] = parse_failed
    base["per_sample"] = per_sample
    base["scored_samples"] = len(pairs)
    if len(pairs) < min_labels:
        base["reason"] = f"可评分样本不足：{len(pairs)} < {min_labels}（parse_failed={parse_failed}）"
        return base

    humans = [p[0] for p in pairs]
    judges = [p[1] for p in pairs]
    rho = spearman(humans, judges)
    r = pearson(humans, judges)
    mae = sum(abs(h - j) for h, j in pairs) / len(pairs)
    agree = sum(1 for h, j in pairs if abs(h - j) <= 0.1) / len(pairs)
    base["spearman"] = round(rho, 6) if rho is not None else None
    base["pearson"] = round(r, 6) if r is not None else None
    base["mae"] = round(mae, 6)
    base["agreement_within_0_1"] = round(agree, 6)
    passed = rho is not None and rho >= spearman_threshold
    base["status"] = "calibrated" if passed else "failed_threshold"
    base["human_calibrated"] = passed
    if not passed:
        base["reason"] = f"Spearman={base['spearman']} 低于阈值 {spearman_threshold}（或相关性无法计算）"
    return base


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Judge 人工校准（P0-B09）")
    ap.add_argument("--samples", type=Path, default=SAMPLES_PATH)
    ap.add_argument("--threshold", type=float, default=DEFAULT_SPEARMAN_THRESHOLD)
    ap.add_argument("--min-labels", type=int, default=DEFAULT_MIN_LABELS)
    args = ap.parse_args(argv)
    try:
        data = load_samples(args.samples)
    except Exception as exc:  # noqa: BLE001
        print(json.dumps({"status": "not_calibrated", "human_calibrated": False, "reason": str(exc)}, ensure_ascii=False))
        return 1
    result = calibrate_from_data(data, spearman_threshold=args.threshold, min_labels=args.min_labels)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
