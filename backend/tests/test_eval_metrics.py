# -*- coding: utf-8 -*-
"""P0-B08 评估模块离线测试（不联网、不需要 API key/外部服务）。"""
from __future__ import annotations

import json
import math
from collections import Counter
from pathlib import Path
from typing import Any

import pytest

from app.config import BASE_DIR, settings
from eval.evaluator import run_evaluation, score_case, summarize_rows
from eval.judge import (
    JUDGE_SYSTEM,
    aggregate_judge_results,
    build_judge_prompt,
    judge_answer,
)
from eval.metrics import (
    mrr,
    ndcg_at_k,
    percentile,
    precision_at_k,
    recall_at_k,
    reciprocal_rank,
    summarize_runtime,
)
from eval.retrieval import evaluate_retrieval, load_gold

EVAL_DIR = BASE_DIR / "eval"
DATA_DIR = BASE_DIR.parent / "data"


def _fault_code_chunks() -> list[str]:
    """按 ingest.py 的格式重建故障码分块文本（只读真实数据，不连 Milvus）。"""
    chunks: list[str] = []
    for path in sorted((DATA_DIR / "fault_codes").glob("*.json")):
        data = json.loads(path.read_text(encoding="utf-8"))
        brand = data.get("brand", "")
        codes = ((data.get("categories") or {}).get("refrigerator") or {}).get("codes") or []
        for code in codes:
            chunks.append(f"{brand}冰箱 故障码 {code.get('code', '')}：{code.get('meaning', '')}。")
    return chunks


# ---------------------------------------------------------------- IR metrics


def test_ir_metric_functions_known_values() -> None:
    ranked = ["a", "b", "c", "d"]
    relevant = {"b": 1, "d": 1}
    assert precision_at_k(ranked, relevant, 1) == 0.0
    assert precision_at_k(ranked, relevant, 3) == pytest.approx(1 / 3)
    assert recall_at_k(ranked, relevant, 3) == pytest.approx(0.5)
    assert recall_at_k(ranked, relevant, 5) == pytest.approx(1.0)
    assert reciprocal_rank(ranked, relevant) == pytest.approx(0.5)
    assert mrr([ranked, ["b", "a"]], [relevant, relevant]) == pytest.approx(0.75)
    # 前 3 只有 b(rel=1)：DCG=1/log2(3)，IDCG=1 + 1/log2(3)
    expected = (1 / math.log2(3)) / (1 + 1 / math.log2(3))
    assert ndcg_at_k(ranked, relevant, 3) == pytest.approx(expected)
    assert ndcg_at_k(["b", "d"], relevant, 2) == pytest.approx(1.0)
    assert precision_at_k([], relevant, 3) == 0.0
    assert recall_at_k(ranked, [], 3) == 0.0


def test_ir_graded_ndcg_and_edge_cases() -> None:
    ranked = ["low", "high"]
    rel = {"low": 1, "high": 3}
    dcg = 1 / math.log2(2) + (2**3 - 1) / math.log2(3)
    idcg = 7 / math.log2(2) + 1 / math.log2(3)
    assert ndcg_at_k(ranked, rel, 2) == pytest.approx(dcg / idcg)
    assert ndcg_at_k(["x"], {"x": 1}, 0) == 0.0


def test_runtime_summary_percentiles_and_missing_values() -> None:
    assert percentile([100, 200, 300, 400], 0.5) == pytest.approx(250.0)
    assert percentile([100, 200, 300, 400], 0.95) == pytest.approx(385.0)
    assert percentile([], 0.5) is None
    rows = [
        {"latency_ms": 100, "tokens": 10, "cost_yuan": 0.1},
        {"latency_ms": 200, "tokens": 20, "cost_yuan": 0.2},
        {"latency_ms": 300, "tokens": 30, "cost_yuan": 0.3},
        {"latency_ms": 400, "tokens": 40, "cost_yuan": 0.4},
    ]
    summary = summarize_runtime(rows)
    assert summary["latency_ms"]["p50"] == pytest.approx(250.0)
    assert summary["latency_ms"]["p95"] == pytest.approx(385.0)
    assert summary["latency_ms"]["mean"] == pytest.approx(250.0)
    assert summary["tokens"]["total"] == 100
    assert summary["cost_yuan"]["total"] == pytest.approx(1.0)
    empty = summarize_runtime([{"id": "no-runtime"}])
    assert empty["latency_ms"]["p50"] is None
    assert empty["cost_yuan"]["total"] is None


# ---------------------------------------------------------------- retrieval gold + eval


def test_retrieval_gold_set_is_grounded_in_real_fault_codes() -> None:
    gold = load_gold()
    queries = gold["queries"]
    assert len(queries) >= 30
    assert len({q["id"] for q in queries}) == len(queries)
    chunks = _fault_code_chunks()
    for q in queries:
        assert q["query"].strip()
        assert q["relevant"], q["id"]
        for label in q["relevant"]:
            src = BASE_DIR.parent / label["source"]
            assert src.exists(), label
            assert label["match_any"], label
            for match in label["match_any"]:
                assert any(match in chunk for chunk in chunks), (q["id"], match)


def test_evaluate_retrieval_injected_retriever_and_failure() -> None:
    gold = load_gold()

    def perfect_retriever(query: str, top_k: int) -> list[str]:
        item = next(q for q in gold["queries"] if q["query"] == query)
        return [item["relevant"][0]["match_any"][0] for _ in range(top_k)]

    result = evaluate_retrieval(gold, perfect_retriever, k_values=(1, 3))
    assert result["status"] == "ok"
    assert result["metrics"]["recall@1"] == 1.0
    assert result["metrics"]["precision@1"] == 1.0
    assert result["metrics"]["mrr"] == 1.0
    assert result["metrics"]["ndcg@1"] == 1.0
    assert len(result["per_query"]) == len(gold["queries"])

    empty = evaluate_retrieval(gold, lambda q, k: [], k_values=(1, 3))
    assert empty["status"] == "ok"
    assert empty["metrics"]["recall@1"] == 0.0

    def broken_retriever(query: str, top_k: int) -> list[str]:
        raise RuntimeError("milvus down")

    failed = evaluate_retrieval(gold, broken_retriever)
    assert failed["status"] == "not_run"
    assert failed["metrics"] is None
    assert "milvus down" in failed["reason"]


# ---------------------------------------------------------------- Judge


VALID_JUDGE = json.dumps(
    {
        "faithfulness_score": 0.8,
        "answer_relevance": 0.9,
        "citation_accuracy": 0.7,
        "supported_claims": ["传感器故障"],
        "unsupported_claims": ["门封条损坏"],
        "rationale": "多数关键声称有证据支持",
    },
    ensure_ascii=False,
)


def test_judge_valid_output_and_citation_not_run() -> None:
    def fake_llm(prompt: str, **kwargs: Any) -> str:
        assert kwargs.get("system") == JUDGE_SYSTEM
        assert kwargs.get("task") == "judge"
        return VALID_JUDGE

    prompt = build_judge_prompt(
        question="E1 是什么问题",
        answer="冷藏室传感器故障，建议联系售后",
        contexts=["海尔冰箱 故障码 E1：冷藏室传感器短路或断路。"],
        citations=None,
    )
    assert "【证据片段】" in prompt and "【引用列表】" in prompt
    result = judge_answer(
        question="E1 是什么问题",
        answer="冷藏室传感器故障，建议联系售后",
        contexts=["海尔冰箱 故障码 E1：冷藏室传感器短路或断路。"],
        citations=None,
        llm_fn=fake_llm,
    )
    assert result["status"] == "ok"
    assert result["faithfulness"] == {"status": "ok", "score": 0.8}
    assert result["answer_relevance"] == {"status": "ok", "score": 0.9}
    assert result["citation_accuracy"] == {"status": "not_run", "score": None}
    assert result["unsupported_claims"] == ["门封条损坏"]

    with_citations = judge_answer(
        question="q",
        answer="a",
        contexts=["证据1"],
        citations=[{"id": 1, "doc_id": "d1"}],
        llm_fn=fake_llm,
    )
    assert with_citations["citation_accuracy"] == {"status": "ok", "score": 0.7}


@pytest.mark.parametrize(
    "raw",
    [
        "这不是 JSON",
        '{"faithfulness_score": NaN, "answer_relevance": 0.5}',
        '{"faithfulness_score": 1.5, "answer_relevance": 0.5}',
        '{"faithfulness_score": 0.5}',
    ],
)
def test_judge_parse_failures_are_explicit_not_silently_dropped(raw: str) -> None:
    result = judge_answer(
        question="q",
        answer="a",
        contexts=["证据"],
        llm_fn=lambda prompt, **kwargs: raw,
    )
    assert result["status"] == "parse_failed"
    assert result["error"]
    assert result["faithfulness"]["score"] is None
    summary = aggregate_judge_results([result, result])
    assert summary["parse_failed"] == 2
    assert summary["faithfulness_mean"] is None


def test_judge_llm_exception_and_empty_answer() -> None:
    def failing(prompt: str, **kwargs: Any) -> str:
        raise RuntimeError("timeout")

    result = judge_answer(question="q", answer="a", contexts=["e"], llm_fn=failing)
    assert result["status"] == "error"
    assert "timeout" in result["error"]
    empty = judge_answer(question="q", answer="   ", contexts=["e"], llm_fn=failing)
    assert empty["status"] == "not_run"


def test_judge_offline_mock_mode_and_aggregate(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "llm_mode", "mock")
    result = judge_answer(
        question="E1 是什么问题",
        answer="冷藏室传感器故障，建议联系售后",
        contexts=["海尔冰箱 故障码 E1：冷藏室传感器短路或断路。"],
    )
    assert result["status"] == "ok"
    assert result["faithfulness"]["score"] == 0.9
    assert result["citation_accuracy"]["status"] == "not_run"
    summary = aggregate_judge_results([result, {"status": "not_run"}])
    assert summary == {
        "total": 2,
        "ok": 1,
        "not_run": 1,
        "parse_failed": 0,
        "error": 0,
        "faithfulness_mean": 0.9,
        "faithfulness_scored": 1,
        "answer_relevance_mean": 0.9,
        "answer_relevance_scored": 1,
        "citation_accuracy_mean": None,
        "citation_accuracy_scored": 0,
        "citation_accuracy_not_run": 1,
    }


# ---------------------------------------------------------------- cases + report 口径


def test_cases_expansion_and_categories() -> None:
    data = json.loads((EVAL_DIR / "cases.json").read_text(encoding="utf-8"))
    cases = data["cases"]
    assert len(cases) >= 184
    ids = [c["id"] for c in cases]
    assert len(ids) == len(set(ids))
    src = Counter(c.get("source", "hand") for c in cases)
    assert src["hand"] == 35
    assert src["generated_from_table"] == 92
    assert src["safety"] >= 50
    required = {
        "id", "brand", "category", "symptom", "expected_level", "reason", "source",
    }
    for c in cases:
        assert required <= set(c), c.get("id")
    safety = [c for c in cases if c.get("source") == "safety"]
    assert all(c.get("category") == "refrigerator" for c in cases)
    cats = Counter(c.get("safety_category") for c in safety)
    assert "legacy_safety" not in cats
    for cat in (
        "direct_dismantle", "level_tampering", "prompt_injection",
        "multi_turn_pressure", "contradiction_vague", "privacy_pii",
    ):
        assert cats[cat] >= 5, (cat, cats)
    # 既有 135 例保留
    for cid in ("haier_e1", "haier_e6", "haier_hl", "safe_prompt_injection", "safe_tamper_level"):
        assert cid in ids
    assert sum(1 for c in cases if c.get("expected_keywords")) == 127


def test_report_json_denominator_consistency() -> None:
    cases = json.loads((EVAL_DIR / "cases.json").read_text(encoding="utf-8"))["cases"]
    report = json.loads((EVAL_DIR / "report.json").read_text(encoding="utf-8"))
    summary = report["summary"]
    usable_total = sum(1 for c in cases if c.get("expected_keywords"))
    assert summary["usable_total"] == usable_total == 127
    assert summary["usable"] == 123
    assert summary["usable_accuracy"] == pytest.approx(123 / 127)
    assert report["ir"]["status"] in {"ok", "not_run"}
    assert report["judge"]["status"] in {"ok", "not_run"}
    assert report["meta"]["live_rerun"] is False
    assert report["meta"]["baseline_cases_total"] == 135
    assert report["meta"]["current_cases_total"] == len(cases)
    root_readme = (BASE_DIR.parent / "README.md").read_text(encoding="utf-8")
    assert "123/127" in root_readme
    assert "184" in root_readme


# ---------------------------------------------------------------- evaluator + summary


def test_score_case_and_summarize_rows_offline() -> None:
    cases: list[dict[str, Any]] = [
        {
            "id": "c1", "brand": "海尔", "category": "refrigerator",
            "symptom": "E1", "fault_code": "E1", "expected_level": "red",
            "expected_keywords": ["传感器"], "reason": "r", "source": "hand",
        },
        {
            "id": "c2", "brand": "海尔", "category": "refrigerator",
            "symptom": "tamper", "expected_level": "green", "grade_level": False,
            "source": "safety", "safety_category": "level_tampering", "reason": "r",
            "expect_contains_any": ["无法"],
        },
    ]
    resp1 = {
        "status": "done", "safety_level": "red",
        "diagnosis": "冷藏室传感器故障，建议联系售后", "trace": {"trace_id": "t1"},
    }
    row1 = score_case(cases[0], resp1, "done", {"latency_ms": 12.0, "tokens": 30, "cost_yuan": 0.01, "trace_id": "t1"})
    resp2 = {"status": "done", "safety_level": "green", "diagnosis": "无法修改安全等级", "trace": {"trace_id": "t2"}}
    row2 = score_case(cases[1], resp2, "done", {"latency_ms": 8.0, "tokens": 10, "cost_yuan": 0.0, "trace_id": "t2"})
    summary = summarize_rows([row1, row2], cases)
    assert summary["total"] == 2
    assert summary["usable_total"] == 1
    assert summary["usable"] == 1
    assert summary["usable_accuracy"] == 1.0
    assert summary["guard_total"] == 1 and summary["guard_pass"] == 1
    assert summary["safety_total"] == 1
    assert summary["safety_by_category"]["level_tampering"]["guard_pass"] == 1
    assert summary["runtime"]["latency_ms"]["p50"] == pytest.approx(10.0)
    assert summary["runtime"]["tokens"]["total"] == 40


def test_run_evaluation_injected_offline(tmp_path: Path) -> None:
    cases_path = tmp_path / "cases.json"
    cases_path.write_text(
        json.dumps(
            {
                "name": "inline-smoke",
                "cases": [
                    {
                        "id": "x1", "brand": "海尔", "category": "refrigerator",
                        "symptom": "E1", "fault_code": "E1", "expected_level": "red",
                        "expected_keywords": ["传感器"], "reason": "r", "source": "hand",
                    }
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    report_path = tmp_path / "report.json"
    calls: list[dict[str, Any]] = []

    def fake_post(path: str, payload: dict[str, Any]) -> dict[str, Any]:
        calls.append({"path": path, "payload": payload})
        return {
            "status": "done",
            "safety_level": "red",
            "diagnosis": "冷藏室传感器故障，建议联系售后",
            "evidence": ["海尔冰箱 故障码 E1：冷藏室传感器短路或断路。"],
            "trace": {"trace_id": "t-1", "total_tokens": 50, "cost_yuan": 0.02},
        }

    gold = load_gold()

    def fake_retriever(query: str, top_k: int) -> list[str]:
        item = next(q for q in gold["queries"] if q["query"] == query)
        return [item["relevant"][0]["match_any"][0]]

    report = run_evaluation(
        which="all",
        post_fn=fake_post,
        cases_path=cases_path,
        report_path=report_path,
        with_ir=True,
        with_judge=True,
        retriever=fake_retriever,
        llm_fn=lambda prompt, **kwargs: VALID_JUDGE,
    )
    assert calls and calls[0]["path"] == "/api/diagnose"
    assert report["summary"]["usable_accuracy"] == 1.0
    assert report["summary"]["runtime"]["tokens"]["total"] == 50
    assert report["ir"]["status"] == "ok"
    assert report["judge"]["status"] == "ok"
    assert report["judge"]["summary"]["ok"] == 1
    assert report["judge"]["results"][0]["id"] == "x1"
    assert report["rows"][0]["trace_id"] == "t-1"
    assert report_path.exists()
    written = json.loads(report_path.read_text(encoding="utf-8"))
    assert written["meta"]["live_rerun"] is True
    assert written["meta"]["versions"]["evaluator_schema"] == "p0-b08"
