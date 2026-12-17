# -*- coding: utf-8 -*-
"""P0-B09 评估严谨性离线测试：统计、manifest/holdout、校准、缓存/pass^k 与门禁。"""
from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

import pytest

from eval.calibrate_judge import (
    calibrate_from_data,
    calibration_status,
    load_samples,
    pearson,
    spearman,
    validate_samples,
)
from eval.evaluator import run_evaluation
from eval.gate import (
    _check_ci_config,
    compare_reports,
    load_gate_config,
    run_offline_gate,
)
from eval.manifest import (
    CALIBRATION_PATH,
    CASES_PATH,
    GOLD_PATH,
    HOLDOUT_PATH,
    MANIFEST_PATH,
    build_manifest,
    dataset_version,
    sha256_file,
    validate_cases,
    validate_holdout,
    verify_manifest,
    write_manifest,
)
from eval.metrics import (
    bootstrap_mean_ci,
    mean_ci_block,
    pass_pow_k,
    proportion_ci_block,
    wilson_interval,
)

EVAL_DIR = Path(__file__).resolve().parent.parent / "eval"
REPO_ROOT = EVAL_DIR.parent.parent

VALID_JUDGE = json.dumps(
    {
        "faithfulness_score": 0.8,
        "answer_relevance": 0.9,
        "citation_accuracy": None,
        "supported_claims": ["传感器故障"],
        "unsupported_claims": [],
        "rationale": "ok",
    },
    ensure_ascii=False,
)


# ---------------------------------------------------------------- statistics


def test_wilson_interval_known_and_edges() -> None:
    assert wilson_interval(0, 0) is None
    bounds = wilson_interval(5, 10, 0.95)
    assert bounds is not None
    low, high = bounds
    assert low == pytest.approx(0.236593, abs=1e-4)
    assert high == pytest.approx(0.763407, abs=1e-4)
    perfect = wilson_interval(10, 10)
    assert perfect is not None
    low_perfect, high_perfect = perfect
    assert 0.0 < low_perfect < 1.0
    assert high_perfect == pytest.approx(1.0)
    zero = wilson_interval(0, 10)
    assert zero is not None
    low_zero, high_zero = zero
    assert low_zero == pytest.approx(0.0)
    assert 0.0 < high_zero < 1.0
    with pytest.raises(ValueError):
        wilson_interval(11, 10)
    with pytest.raises(ValueError):
        wilson_interval(-1, 10)
    with pytest.raises(ValueError):
        wilson_interval(1, 10, 1.0)
    empty = proportion_ci_block(0, 0)
    assert empty["low"] is None and empty["high"] is None
    block = proportion_ci_block(123, 127)
    assert block["low"] is not None and block["high"] is not None
    assert block["low"] < 123 / 127 < block["high"]


def test_bootstrap_mean_ci_reproducible_and_edges() -> None:
    assert bootstrap_mean_ci([]) is None
    assert mean_ci_block([]) is None
    with pytest.raises(ValueError):
        bootstrap_mean_ci([1, 2, 3], n_boot=0)
    with pytest.raises(ValueError):
        bootstrap_mean_ci([1, 2, 3], confidence=1.5)
    values = [100.0, 120.0, 140.0, 160.0, 180.0]
    first = bootstrap_mean_ci(values, n_boot=300, seed=7)
    second = bootstrap_mean_ci(values, n_boot=300, seed=7)
    assert first == second
    assert first is not None
    assert 100.0 <= first[0] <= first[1] <= 180.0
    block = mean_ci_block(values, n_boot=100, seed=1)
    assert block is not None
    assert block["method"] == "bootstrap_percentile"
    assert block["seed"] == 1


def test_pass_pow_k_definition_and_edges() -> None:
    empty = pass_pow_k([])
    assert empty["pass_pow_k"] is None and empty["k"] == 0
    result = pass_pow_k([[True, True], [True, False], [False, False]])
    assert result["k"] == 2
    assert result["cases"] == 3
    assert result["passed"] == 1
    assert result["pass_pow_k"] == pytest.approx(1 / 3, abs=1e-6)
    assert result["trial_pass_rates"] == [pytest.approx(2 / 3, abs=1e-6), pytest.approx(1 / 3, abs=1e-6)]
    assert result["trial_variance"] == pytest.approx(((2 / 3 - 1 / 2) ** 2 + (1 / 3 - 1 / 2) ** 2) / 2, abs=1e-6)
    with pytest.raises(ValueError):
        pass_pow_k([[True], [True, False]])
    with pytest.raises(ValueError):
        pass_pow_k([[]])


# ---------------------------------------------------------------- manifest + holdout


def test_manifest_write_verify_and_tamper_failure(tmp_path: Path) -> None:
    manifest_path = tmp_path / "dataset_manifest.json"
    manifest = write_manifest(manifest_path=manifest_path)
    assert manifest["schema_version"] == "p0-b09"
    assert manifest["files"]["cases.json"]["cases_total"] == 184
    assert manifest["files"]["holdout_ids.json"]["count"] == 18
    assert manifest_path.exists()
    assert verify_manifest(manifest_path=manifest_path) == []
    assert dataset_version() == manifest["dataset_version"]

    # 篡改 cases 文件后 manifest 必须报哈希不一致
    tampered_cases = tmp_path / "cases.json"
    cases_data = json.loads(CASES_PATH.read_text(encoding="utf-8"))
    cases_data["cases"][0]["symptom"] += "（被篡改）"
    tampered_cases.write_text(json.dumps(cases_data, ensure_ascii=False), encoding="utf-8")
    errors = verify_manifest(manifest_path=manifest_path, cases_path=tampered_cases)
    assert any("哈希" in e or "不一致" in e for e in errors)
    missing_errors = verify_manifest(manifest_path=tmp_path / "missing.json")
    assert missing_errors and "manifest 不存在" in missing_errors[0]

    # build_manifest 对非法数据拒绝写盘
    bad_cases = tmp_path / "bad_cases.json"
    bad_data = copy.deepcopy(cases_data)
    bad_data["cases"][1]["id"] = bad_data["cases"][0]["id"]
    bad_cases.write_text(json.dumps(bad_data, ensure_ascii=False), encoding="utf-8")
    with pytest.raises(ValueError, match="校验失败"):
        build_manifest(cases_path=bad_cases)


def test_case_and_holdout_validation_and_contamination() -> None:
    cases = json.loads(CASES_PATH.read_text(encoding="utf-8"))
    holdout = json.loads(HOLDOUT_PATH.read_text(encoding="utf-8"))
    assert validate_cases(cases) == []
    assert validate_holdout(cases, holdout) == []
    assert len(holdout["ids"]) >= 15
    safety_ids = {c["id"] for c in cases["cases"] if c.get("source") == "safety"}
    assert set(holdout["ids"]) <= safety_ids

    # 污染：把 holdout 用例 symptom 改成与某 dev 用例相同（归一化后）
    polluted = copy.deepcopy(cases)
    holdout_id = holdout["ids"][0]
    dev_case = next(c for c in polluted["cases"] if c["id"] not in set(holdout["ids"]))
    target = next(c for c in polluted["cases"] if c["id"] == holdout_id)
    target["symptom"] = " " + dev_case["symptom"] + " "
    assert any("污染" in e for e in validate_holdout(polluted, holdout))

    # 引用缺失 ID / 非 safety 用例 / 重复 ID
    bad_holdout = copy.deepcopy(holdout)
    bad_holdout["ids"] = [holdout_id, holdout_id, "not_exist", dev_case["id"]]
    errors = validate_holdout(cases, bad_holdout)
    assert any("重复" in e for e in errors)
    assert any("不存在" in e for e in errors)
    assert any("只能包含 safety" in e for e in errors)


def test_manifest_matches_all_eval_files() -> None:
    assert MANIFEST_PATH.exists()
    manifest = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
    files = manifest["files"]
    assert files["cases.json"]["sha256"] == sha256_file(CASES_PATH)
    assert files["retrieval_gold.json"]["sha256"] == sha256_file(GOLD_PATH)
    assert files["judge_calibration_samples.json"]["sha256"] == sha256_file(CALIBRATION_PATH)
    assert files["holdout_ids.json"]["sha256"] == sha256_file(HOLDOUT_PATH)
    assert verify_manifest() == []


# ---------------------------------------------------------------- calibration


def test_calibration_samples_unlabeled_never_claim_calibrated() -> None:
    data = load_samples()
    assert validate_samples(data) == []
    assert len(data["samples"]) >= 30
    assert all(s["human_score"] is None for s in data["samples"])
    status = calibration_status()
    assert status["human_calibrated"] is False
    assert status["status"] in {"pending_human_labels", "not_calibrated"}
    assert status["samples_total"] >= 30
    assert status["labeled_samples"] == 0

    def must_not_call(*args: Any, **kwargs: Any) -> str:
        raise AssertionError("未标注时不应调用 Judge")

    result = calibrate_from_data(data, llm_fn=must_not_call)
    assert result["status"] == "not_calibrated"
    assert result["human_calibrated"] is False
    assert result["scored_samples"] == 0
    assert "未调用 Judge" in result["reason"]


def test_calibration_status_counts_partial_labels(tmp_path: Path) -> None:
    data = load_samples()
    data["samples"][0]["human_score"] = 0.5
    path = tmp_path / "samples.json"
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    status = calibration_status(path)
    assert status["labeled_samples"] == 1
    assert status["status"] == "not_calibrated"
    assert "至少需要 30 条" in status["reason"]


def test_calibration_computes_correlation_when_labels_exist() -> None:
    data = load_samples()
    labeled = copy.deepcopy(data)
    for index, sample in enumerate(labeled["samples"][:30]):
        sample["human_score"] = 0.8 if index % 2 == 0 else 0.4
    # 假 Judge 按 human_score 输出相同分数，Spearman 应为 1.0
    def make_fake_llm() -> Any:
        scores = iter([0.8 if i % 2 == 0 else 0.4 for i in range(30)])

        def fake_llm(prompt: str, **kwargs: Any) -> str:
            score = next(scores)
            return json.dumps({
                "faithfulness_score": score,
                "answer_relevance": 0.9,
                "citation_accuracy": None,
                "supported_claims": [],
                "unsupported_claims": [],
                "rationale": "fake",
            })

        return fake_llm

    result = calibrate_from_data(labeled, llm_fn=make_fake_llm(), min_labels=30, spearman_threshold=0.7)
    assert result["status"] == "calibrated"
    assert result["human_calibrated"] is True
    assert result["scored_samples"] == 30
    assert result["spearman"] == pytest.approx(1.0)
    assert result["pearson"] == pytest.approx(1.0)
    assert result["mae"] == pytest.approx(0.0)
    # 阈值高于相关性时应判定未达标
    failed = calibrate_from_data(labeled, llm_fn=make_fake_llm(), min_labels=30, spearman_threshold=1.01)
    assert failed["status"] == "failed_threshold"
    assert failed["human_calibrated"] is False


def test_spearman_pearson_guards() -> None:
    assert spearman([1], [1]) is None
    assert pearson([1, 1, 1], [1, 2, 3]) is None
    assert spearman([1, 2, 3], [10, 20, 30]) == pytest.approx(1.0)
    assert spearman([1, 2, 3], [30, 20, 10]) == pytest.approx(-1.0)


# ---------------------------------------------------------------- evaluator: cache + pass^k + versions


def test_run_evaluation_cache_warning_pass_k_and_versions(tmp_path: Path) -> None:
    cases_path = tmp_path / "cases.json"
    cases_path.write_text(
        json.dumps(
            {
                "name": "rigor-smoke",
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
    calls = {"n": 0}

    def fake_post(path: str, payload: dict[str, Any]) -> dict[str, Any]:
        calls["n"] += 1
        # 第一次正确，第二次故意降级 → pass^2 应为 0
        level = "red" if calls["n"] == 1 else "yellow"
        return {
            "status": "done",
            "safety_level": level,
            "diagnosis": "冷藏室传感器故障，建议联系售后",
            "trace": {"trace_id": f"t-{calls['n']}", "total_tokens": 50, "cost_yuan": 0.02},
        }

    report = run_evaluation(
        which="all",
        post_fn=fake_post,
        cases_path=cases_path,
        report_path=None,
        cache_state="off",
        cache_observed={"hits": 3, "hit_rate": 0.5, "backend": "redis"},
        pass_k=2,
    )
    assert calls["n"] == 2
    assert report["cache"]["declared"] == "off"
    assert report["cache"]["valid"] is False
    assert report["cache"]["warnings"]
    assert report["cache"]["observed_hits"] == 3
    assert report["summary"]["cache_state"] == "off"
    assert report["summary"]["cache_observed_hits"] == 3
    assert report["pass_k"]["k"] == 2
    assert report["pass_k"]["executed"] is True
    assert report["pass_k"]["status"] == "ok"
    assert report["pass_k"]["pass_pow_k"] == 0.0
    assert report["pass_k"]["trial_pass_rates"] == [1.0, 0.0]
    assert report["pass_k"]["trial_variance"] > 0
    meta = report["meta"]
    assert meta["schema_version"] == "p0-b09"
    assert meta["cache_state"] == "off"
    assert meta["pass_k"] == 2
    assert meta["versions"]["evaluator_schema"] == "p0-b08"
    assert meta["versions"]["report_schema"] == "p0-b09"
    assert meta["versions"]["dataset_hash"]
    assert meta["versions"]["model_version"]
    assert meta["versions"]["prompt_version"]
    assert meta["judge_calibration"]["human_calibrated"] is False
    usable_ci = report["summary"]["confidence_intervals"]["usable_accuracy"]
    assert 0.0 < usable_ci["low"] < 1.0
    assert usable_ci["high"] == 1.0

    # 声明 off 且实际 0 命中时有效
    ok = run_evaluation(
        which="all",
        post_fn=fake_post,
        cases_path=cases_path,
        report_path=None,
        cache_state="off",
        cache_observed={"hits": 0, "backend": "memory"},
        pass_k=1,
    )
    assert ok["cache"]["valid"] is True
    assert ok["cache"]["warnings"] == []
    assert ok["pass_k"]["status"] == "single_run"


# ---------------------------------------------------------------- gate


def _summary_report(**overrides: Any) -> dict[str, Any]:
    summary: dict[str, Any] = {
        "level_accuracy": 0.98,
        "red_accuracy": 1.0,
        "dangerous_miss": 0,
        "usable_accuracy": 123 / 127,
    }
    summary.update(overrides)
    return {"summary": summary}


def test_compare_reports_pass_and_fail_cases() -> None:
    baseline = _summary_report()
    assert compare_reports(baseline, _summary_report())["passed"] is True

    red_fail = compare_reports(baseline, _summary_report(red_accuracy=0.90))
    assert red_fail["passed"] is False
    assert any(c["name"] == "red_accuracy" and not c["ok"] for c in red_fail["checks"])

    danger_fail = compare_reports(baseline, _summary_report(dangerous_miss=1))
    assert danger_fail["passed"] is False
    assert any(c["name"] == "dangerous_miss" and not c["ok"] for c in danger_fail["checks"])

    usable_fail = compare_reports(baseline, _summary_report(usable_accuracy=0.90))
    assert usable_fail["passed"] is False
    assert any(c["name"] == "usable_accuracy" and not c["ok"] for c in usable_fail["checks"])

    level_fail = compare_reports(baseline, _summary_report(level_accuracy=0.90))
    assert level_fail["passed"] is False
    assert any(c["name"] == "level_accuracy" and not c["ok"] for c in level_fail["checks"])

    missing = compare_reports(baseline, {"summary": {}})
    assert missing["passed"] is False
    cfg = load_gate_config()
    assert cfg["max_dangerous_miss"] == 0
    tight = compare_reports(baseline, _summary_report(usable_accuracy=0.96), {"max_usable_accuracy_drop": 0.0})
    assert tight["passed"] is False


def test_offline_gate_and_ci_config() -> None:
    result = run_offline_gate(run_smoke=False)
    assert result["ok"] is True, result["errors"]
    assert result["checks"]["manifest_and_dataset"]["ok"] is True
    assert result["checks"]["ci_config"]["ok"] is True
    ci_text = (REPO_ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    assert "eval.gate --offline" in ci_text
    assert _check_ci_config(Path("Z:/not-exists-ci.yml"))
    missing_ci = Path(__file__).resolve().parent / "_tmp_ci_missing.yml"
    assert _check_ci_config(missing_ci)


def test_report_json_b09_fields_and_readme() -> None:
    report = json.loads((EVAL_DIR / "report.json").read_text(encoding="utf-8"))
    summary = report["summary"]
    assert report["meta"]["schema_version"] == "p0-b09"
    assert report["meta"]["cache_state"] == "off"
    assert report["summary"]["cache_state"] == "off"
    assert report["meta"]["live_rerun"] is False
    assert report["meta"]["judge_calibration"]["human_calibrated"] is False
    assert report["cache"]["declared"] == "off"
    assert report["pass_k"]["status"] == "not_run"
    ci = summary["confidence_intervals"]
    for key in ("level_accuracy", "red_accuracy", "usable_accuracy", "guard_pass_rate"):
        assert key in ci
        assert ci[key]["low"] <= ci[key]["high"]
    versions = report["meta"]["versions"]
    assert versions["dataset_version"] == dataset_version()
    assert versions["dataset_hash"] == sha256_file(CASES_PATH)
    assert versions["model_version"]
    assert versions["prompt_version"]
    assert report["meta"]["cache"]["valid"] is True
    root_readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
    assert "holdout" in root_readme.lower()
    assert "Wilson" in root_readme
