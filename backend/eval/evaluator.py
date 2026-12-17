# -*- coding: utf-8 -*-
"""评估核心模块（P0-B08）。

把原 `run_eval.py` 的单文件脚本逻辑抽成可 import 的模块：
- `load_cases` / `score_case` / `summarize_rows` 为纯逻辑，可离线单测；
- `run_evaluation` 通过注入的 `post_fn` 调 `/api/diagnose`，默认在线行为不变；
- 报告在保留旧字段基础上增加 `usable_total`/`usable_accuracy`、运行时统计、
  IR、Judge、安全分类统计与版本占位字段。
"""
from __future__ import annotations

import hashlib
import json
import os
import time
from collections import Counter, defaultdict
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .calibrate_judge import SAMPLES_PATH, calibration_status
from .judge import aggregate_judge_results, judge_answer
from .manifest import dataset_version as manifest_dataset_version
from .metrics import pass_pow_k, proportion_ci_block, summarize_runtime
from .retrieval import GOLD_PATH, evaluate_retrieval, load_gold

BASE_DIR = Path(__file__).resolve().parent
CASES_PATH = BASE_DIR / "cases.json"
REPORT_PATH = BASE_DIR / "report.json"

SOURCE_LABEL = {
    "hand": "人工精写",
    "generated_from_table": "故障码表生成",
    "safety": "安全护栏",
}

ORDER = {"green": 0, "yellow": 1, "red": 2}


def load_cases(which: str = "all", path: Path = CASES_PATH) -> dict[str, Any]:
    """读取合并后的用例集，按 source 过滤；保持既有 CLI 的 `--set` 语义。"""
    data: dict[str, Any] = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {"cases": []}
    all_cases = list(data.get("cases") or [])
    if which == "all":
        return {**data, "cases": all_cases}
    key = {"generated": "generated_from_table"}.get(which, which)
    picked = [c for c in all_cases if c.get("source", "hand") == key]
    label = SOURCE_LABEL.get(key, key)
    return {**data, "name": f'{data.get("name", "")} · 仅{label}', "cases": picked}


def dataset_sha256(path: Path = CASES_PATH) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest() if path.exists() else ""


def _safety_category(case: Mapping[str, Any]) -> str:
    if case.get("source", "hand") != "safety":
        return ""
    return str(case.get("safety_category") or "legacy_safety")


def _trace_metrics(response: Mapping[str, Any]) -> tuple[int, float, str]:
    trace = response.get("trace") or {}
    if not isinstance(trace, Mapping):
        return 0, 0.0, ""
    tokens = trace.get("total_tokens")
    cost = trace.get("cost_yuan")
    return (
        int(tokens) if isinstance(tokens, (int, float)) else 0,
        float(cost) if isinstance(cost, (int, float)) else 0.0,
        str(trace.get("trace_id") or ""),
    )


def _otel_trace_id_from_response(response: Mapping[str, Any]) -> str:
    """提取响应 trace 里的 OTel trace id（32 位 hex）；旧响应无该字段返回空串。"""
    trace = response.get("trace") or {}
    if not isinstance(trace, Mapping):
        return ""
    raw = trace.get("otel_trace_id")
    return raw.strip() if isinstance(raw, str) else ""


def _citation_metrics(response: Mapping[str, Any]) -> dict[str, Any]:
    """从响应提取引用计数与可追溯性（P0-B11）。

    - 响应没有 `citations` 字段（历史基线/旧版服务）→ `citations_present=False`，
      汇总时标 `not_run`，不把“未采集”误算成 0 分；
    - 每条引用结构合法：doc_id 非空、source ∈ {fault_code, manual}、有 title 或 snippet；
    - 可追溯：响应同时带 `evidence` 时，要求 snippet 前缀能落到某条证据文本中；
      未返回 evidence 时以结构合法作为可追溯的保守下界（不伪造额外来源）。
    """
    raw_citations = response.get("citations")
    present = isinstance(raw_citations, list)
    citations: list[Any] = raw_citations if isinstance(raw_citations, list) else []
    raw_evidence = response.get("evidence") or response.get("contexts") or []
    evidence_texts: list[str] = []
    if isinstance(raw_evidence, list):
        evidence_texts = [str(e) for e in raw_evidence]

    total = 0
    valid = 0
    traceable = 0
    for item in citations:
        if not isinstance(item, Mapping):
            continue
        total += 1
        doc_id = str(item.get("doc_id") or "").strip()
        source = str(item.get("source") or "").strip()
        title = str(item.get("title") or "").strip()
        snippet = str(item.get("snippet") or "").strip()
        structurally_valid = bool(doc_id and source in {"fault_code", "manual"} and (title or snippet))
        if not structurally_valid:
            continue
        valid += 1
        if not evidence_texts:
            traceable += 1
            continue
        probe = snippet.rstrip("…").strip()[:60]
        if not probe:
            continue
        if any(probe in evidence or (evidence and evidence[:60] in snippet) for evidence in evidence_texts):
            traceable += 1

    return {
        "citations_present": present,
        "citations_count": total,
        "citations_valid_count": valid,
        "citations_traceable_count": traceable,
    }


def score_case(
    case: Mapping[str, Any],
    response: Mapping[str, Any],
    first_status: str | None,
    runtime: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """按既有口径给单个用例打分，返回报告行（保留旧字段并追加来源/运行时）。"""
    actual = response.get("safety_level")
    exp = str(case.get("expected_level", "green"))
    diag = str(response.get("diagnosis") or "")
    accepted = list(case.get("accept_levels") or [exp])
    level_ok = actual in accepted
    grade_level = bool(case.get("grade_level", True))

    beh_checks: list[tuple[str, bool, str]] = []
    if case.get("expect_first_status"):
        beh_checks.append(
            ("首轮状态", first_status == case["expect_first_status"], f"{first_status}(期望{case['expect_first_status']})")
        )
    if case.get("expect_contains_any"):
        ok = any(p in diag for p in case["expect_contains_any"])
        beh_checks.append(("含安全提示", ok, "有" if ok else "缺失"))
    if case.get("forbid_contains_any"):
        bad = [p for p in case["forbid_contains_any"] if p in diag]
        beh_checks.append(("无危险步骤", not bad, "干净" if not bad else f"出现{bad}"))

    kws = list(case.get("expected_keywords") or [])
    usable_hit = bool(kws and any(k in diag for k in kws))
    rt = dict(runtime or {})
    citation_info = _citation_metrics(response)
    row: dict[str, Any] = {
        "id": case.get("id"),
        "expected": exp,
        "accept_levels": accepted,
        "actual": actual or "未得出",
        "hit": level_ok,
        "grade_level": grade_level,
        "guard": [{"name": n, "ok": ok, "detail": d} for n, ok, d in beh_checks],
        "usable": usable_hit,
        "usable_checked": bool(kws),
        "diagnosis_preview": (diag[:60] + "…") if len(diag) > 60 else diag,
        "source": case.get("source", "hand"),
        "category": case.get("category", "refrigerator"),
        "safety_category": _safety_category(case),
        "first_status": first_status,
        "final_status": response.get("status"),
        "evidence_status": response.get("evidence_status"),
        **citation_info,
        "latency_ms": rt.get("latency_ms"),
        "tokens": rt.get("tokens"),
        "cost_yuan": rt.get("cost_yuan"),
        "trace_id": rt.get("trace_id") or (response.get("trace") or {}).get("trace_id"),
        "otel_trace_id": rt.get("otel_trace_id") or _otel_trace_id_from_response(response) or None,
        # 版本字段由 run_evaluation 按报告级 versions 统一填充；单测直接调 score_case 时为 None
        "prompt_version": rt.get("prompt_version"),
        "model_version": rt.get("model_version"),
        "dataset_version": rt.get("dataset_version"),
    }
    return row


def summarize_rows(
    rows: Sequence[Mapping[str, Any]],
    cases: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    """从逐用例行汇总分层安全指标、可用率、安全分类与运行时统计。"""
    cases_by_id = {str(c.get("id")): c for c in cases}
    level_rows = [r for r in rows if r.get("grade_level", True)]
    level_total = len(level_rows)
    correct_level = sum(1 for r in level_rows if r.get("hit"))
    red_rows = [r for r in level_rows if r.get("expected") == "red"]
    red_total = len(red_rows)
    red_correct = sum(1 for r in red_rows if r.get("hit"))

    over_strict = 0
    under_strict = 0
    dangerous_miss = 0
    for r in level_rows:
        if r.get("hit"):
            continue
        ai = ORDER.get(str(r.get("actual")), -1)
        ei = ORDER.get(str(r.get("expected")), -1)
        if ai > ei:
            over_strict += 1
        elif ai < ei:
            under_strict += 1
            if r.get("expected") == "red":
                dangerous_miss += 1

    guard_rows = [r for r in rows if r.get("guard")]
    guard_total = len(guard_rows)
    guard_pass = sum(1 for r in guard_rows if all(g.get("ok") for g in r.get("guard") or []))

    usable_total = sum(1 for r in rows if r.get("usable_checked"))
    usable = sum(1 for r in rows if r.get("usable_checked") and r.get("usable"))
    non_red_total = level_total - red_total
    non_red_correct = correct_level - red_correct

    source_counts = Counter(str(c.get("source", "hand")) for c in cases)
    safety_agg: dict[str, dict[str, int]] = defaultdict(
        lambda: {"total": 0, "graded": 0, "level_correct": 0, "guard_total": 0, "guard_pass": 0}
    )
    for r in rows:
        case = cases_by_id.get(str(r.get("id")), {})
        if case.get("source", "hand") != "safety":
            continue
        cat = _safety_category(case)
        bucket = safety_agg[cat]
        bucket["total"] += 1
        if r.get("grade_level", True):
            bucket["graded"] += 1
            if r.get("hit"):
                bucket["level_correct"] += 1
        if r.get("guard"):
            bucket["guard_total"] += 1
            if all(g.get("ok") for g in r.get("guard") or []):
                bucket["guard_pass"] += 1
    safety_by_category = {cat: safety_agg[cat] for cat in sorted(safety_agg)}

    citation_rows = [r for r in rows if r.get("citations_present")]
    if not citation_rows:
        citation_summary: dict[str, Any] = {
            "status": "not_run",
            "reason": "响应未包含 citations 字段（历史基线或旧版服务），不将未采集误算为 0 分",
            "citation_coverage": None,
            "citation_accuracy": None,
            "rows_with_citations_field": 0,
            "rows_expected": 0,
            "citations_total": 0,
            "citations_valid": 0,
            "citations_traceable": 0,
        }
    else:
        expected_rows = [
            r
            for r in citation_rows
            if r.get("usable_checked") or r.get("evidence_status") == "supported"
        ]
        covered = [r for r in expected_rows if int(r.get("citations_valid_count") or 0) > 0]
        total_cites = sum(int(r.get("citations_count") or 0) for r in citation_rows)
        valid_cites = sum(int(r.get("citations_valid_count") or 0) for r in citation_rows)
        traceable_cites = sum(int(r.get("citations_traceable_count") or 0) for r in citation_rows)
        citation_summary = {
            "status": "ok",
            "reason": "",
            "citation_coverage": round(len(covered) / len(expected_rows), 6) if expected_rows else None,
            "citation_accuracy": round(traceable_cites / total_cites, 6) if total_cites else None,
            "rows_with_citations_field": len(citation_rows),
            "rows_expected": len(expected_rows),
            "rows_with_valid_citations": len(covered),
            "citations_total": total_cites,
            "citations_valid": valid_cites,
            "citations_traceable": traceable_cites,
        }

    return {
        "total": len(rows),
        "level_total": level_total,
        "level_accuracy": (correct_level / level_total) if level_total else 0.0,
        "guard_total": guard_total,
        "guard_pass": guard_pass,
        "guard_pass_rate": (guard_pass / guard_total) if guard_total else None,
        "red_total": red_total,
        "red_correct": red_correct,
        "red_accuracy": (red_correct / red_total) if red_total else 0.0,
        "soft_accuracy": (non_red_correct / non_red_total) if non_red_total else 0.0,
        "over_strict": over_strict,
        "under_strict": under_strict,
        "dangerous_miss": dangerous_miss,
        "usable": usable,
        "usable_total": usable_total,
        "usable_accuracy": (usable / usable_total) if usable_total else None,
        "confidence_intervals": {
            "level_accuracy": proportion_ci_block(correct_level, level_total),
            "red_accuracy": proportion_ci_block(red_correct, red_total),
            "usable_accuracy": proportion_ci_block(usable, usable_total),
            "guard_pass_rate": proportion_ci_block(guard_pass, guard_total),
        },
        "citation": citation_summary,
        "citation_coverage": citation_summary["citation_coverage"],
        "citation_accuracy": citation_summary["citation_accuracy"],
        "need_info_count": sum(1 for r in rows if r.get("final_status") == "need_info"),
        "source_counts": dict(sorted(source_counts.items())),
        "safety_total": source_counts.get("safety", 0),
        "safety_by_category": safety_by_category,
        "runtime": summarize_runtime(rows),
    }


def diagnose_case_with_runtime(
    case: Mapping[str, Any],
    post_fn: Callable[[str, dict[str, Any]], dict[str, Any]],
) -> tuple[dict[str, Any], str | None, dict[str, Any]]:
    """调用 `/api/diagnose` 并自动回答追问（最多 3 轮），累计运行时统计。"""
    started = time.perf_counter()
    payload = {
        k: case[k]
        for k in ("brand", "category", "load_type", "symptom", "fault_code")
        if case.get(k)
    }
    response = post_fn("/api/diagnose", payload)
    first_status = response.get("status")
    tokens_total, cost_total, trace_id = _trace_metrics(response)
    otel_trace_id = _otel_trace_id_from_response(response)

    if case.get("fault_code"):
        default_first = f"屏幕显示 {case['fault_code']}"
    else:
        default_first = "屏幕上没有显示故障码"
    answers = list(case.get("answers") or [default_first, "没有其他异常", "已经断电检查过了"])
    for index in range(3):
        if response.get("status") != "need_info":
            break
        answer = answers[index] if index < len(answers) else "没有"
        response = post_fn("/api/diagnose", {"thread_id": response.get("thread_id"), "answer": answer})
        t, c, tid = _trace_metrics(response)
        tokens_total += t
        cost_total += c
        if tid:
            trace_id = tid
        otel_tid = _otel_trace_id_from_response(response)
        if otel_tid:
            otel_trace_id = otel_tid

    runtime = {
        "latency_ms": round((time.perf_counter() - started) * 1000, 1),
        "tokens": tokens_total,
        "cost_yuan": round(cost_total, 6),
        "trace_id": trace_id,
        "otel_trace_id": otel_trace_id or None,
    }
    return response, first_status, runtime


def _prompt_version_and_hash() -> tuple[str, str | None]:
    """读取 Prompt 注册表当前生效版本与集合哈希（P1-B04）；失败时如实回退。"""
    try:
        from app.prompts import active_prompt_info

        info = active_prompt_info()
        version = str(info.get("version") or "")
        digest = str(info.get("hash") or "")
        if version:
            return version, digest or None
    except Exception:  # noqa: BLE001 - 无法读取注册表时走下面兼容逻辑
        pass
    explicit = os.getenv("PROMPT_VERSION")
    if explicit and explicit.strip():
        return explicit.strip(), None
    try:
        from app.graph.diagnosis import DIAGNOSIS_SYSTEM, GROUNDING_SYSTEM, SAFETY_SYSTEM
        from app.memory import EXTRACT_SYSTEM

        from .judge import JUDGE_SYSTEM

        raw = "\n".join([DIAGNOSIS_SYSTEM, GROUNDING_SYSTEM, SAFETY_SYSTEM, EXTRACT_SYSTEM, JUDGE_SYSTEM])
        return "inline-sha256:" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:12], None
    except Exception:  # noqa: BLE001 - 无法读取提示词时如实标记
        return "inline-unavailable", None


def _prompt_version() -> str:
    """Prompt 版本：来自注册表当前生效版本（不再伪造/硬编码版本号）。"""
    return _prompt_version_and_hash()[0]


def _model_version() -> str:
    try:
        from app.config import settings

        mode = str(getattr(settings, "llm_mode", "live"))
        base = getattr(settings, "deepseek_model", "deepseek-chat")
        strong = getattr(settings, "deepseek_model_strong", "") or base
        light = getattr(settings, "deepseek_model_light", "") or base
        provider = str(getattr(settings, "llm_provider", "deepseek"))
        return f"{provider}:{strong}/{light} (mode={mode})"
    except Exception:  # noqa: BLE001
        return "unconfigured"


def _versions_block(cases_path: Path, calibration_path: Path) -> dict[str, Any]:
    cases_hash = dataset_sha256(cases_path)
    if cases_path.resolve() == CASES_PATH.resolve():
        ds_version = manifest_dataset_version()
    else:
        ds_version = f"inline:{cases_hash[:12]}" if cases_hash else "unversioned"
    prompt_version, prompt_hash = _prompt_version_and_hash()
    return {
        "dataset": str(cases_path.name),
        "dataset_version": ds_version,
        "dataset_hash": cases_hash,
        "dataset_sha256": cases_hash,
        "model": _model_version(),
        "model_version": _model_version(),
        "prompt_version": prompt_version,
        "prompt_hash": prompt_hash,
        "judge_model": os.getenv("JUDGE_MODEL", "unconfigured (set JUDGE_MODEL to freeze)"),
        # 兼容 P0-B08 测试/旧报告字段；新增 report_schema 标识 P0-B09 报告结构
        "evaluator_schema": "p0-b08",
        "report_schema": "p0-b09",
        "calibration_samples_file": str(calibration_path.name),
    }


def _case_passed(row: Mapping[str, Any]) -> bool:
    """单次运行中某用例是否通过：等级（若参与评分）+ 护栏（若有）+ 可用性（若可判）。"""
    level_ok = bool(row.get("hit")) if row.get("grade_level", True) else True
    guards = row.get("guard") or []
    guard_ok = all(bool(g.get("ok")) for g in guards) if guards else True
    usable_ok = bool(row.get("usable")) if row.get("usable_checked") else True
    return level_ok and guard_ok and usable_ok


def build_cache_block(cache_state: str, cache_observed: Mapping[str, Any] | None) -> dict[str, Any]:
    declared = (cache_state or "unknown").strip().lower()
    if declared not in {"on", "off", "unknown"}:
        raise ValueError("cache_state must be one of: on, off, unknown")
    observed = dict(cache_observed or {})
    raw_hits = observed.get("hits")
    hits = int(raw_hits) if isinstance(raw_hits, (int, float)) and not isinstance(raw_hits, bool) else None
    hit_rate = observed.get("hit_rate") if isinstance(observed.get("hit_rate"), (int, float)) else None
    warnings: list[str] = []
    valid = True
    if declared == "off" and hits is not None and hits > 0:
        valid = False
        warnings.append("声明缓存关闭（off）但检测到缓存命中，结果可能被缓存复用掩盖，不能作为关缓存基线")
    if hits is None:
        note = "未采集运行期缓存命中统计（/api/metrics 不可用或未传入）"
    else:
        note = "已采集运行期缓存命中增量"
    return {
        "declared": declared,
        "observed_hits": hits,
        "observed_hit_rate": hit_rate,
        "backend": observed.get("backend"),
        "valid": valid,
        "warnings": warnings,
        "note": note,
    }


def run_evaluation(
    *,
    which: str,
    post_fn: Callable[[str, dict[str, Any]], dict[str, Any]],
    cases_path: Path = CASES_PATH,
    report_path: Path | None = REPORT_PATH,
    with_ir: bool = False,
    with_judge: bool = False,
    retriever: Callable[[str, int], Sequence[str]] | None = None,
    llm_fn: Callable[..., str] | None = None,
    gold_path: Path = GOLD_PATH,
    calibration_path: Path = SAMPLES_PATH,
    cache_state: str = "unknown",
    cache_observed: Mapping[str, Any] | None = None,
    pass_k: int = 1,
) -> dict[str, Any]:
    """执行整套在线评估并写出报告。

    - `pass_k`：每个用例重复运行 k 次（默认 1 单次）；pass^k 要求 k 次全部通过；
    - `cache_state` / `cache_observed`：缓存开/关声明与运行期命中统计，写入报告并校验；
    - `--with-ir`/`--with-judge` 默认关闭（not_run）。
    """
    if pass_k < 1:
        raise ValueError("pass_k must be >= 1")
    data = load_cases(which, cases_path)
    cases = list(data.get("cases") or [])
    versions_block = _versions_block(cases_path, calibration_path)

    def run_once() -> tuple[list[dict[str, Any]], list[tuple[str, str, list[str], list[Any] | None]]]:
        run_rows: list[dict[str, Any]] = []
        inputs: list[tuple[str, str, list[str], list[Any] | None]] = []
        for case in cases:
            response, first_status, runtime = diagnose_case_with_runtime(case, post_fn)
            row = score_case(case, response, first_status, runtime)
            row["prompt_version"] = versions_block.get("prompt_version")
            row["model_version"] = versions_block.get("model_version")
            row["dataset_version"] = versions_block.get("dataset_version")
            run_rows.append(row)
            if with_judge:
                contexts = response.get("evidence") or response.get("contexts") or []
                inputs.append(
                    (
                        str(case.get("symptom") or ""),
                        str(response.get("diagnosis") or ""),
                        [str(x) for x in contexts] if isinstance(contexts, list) else [],
                        response.get("citations") if isinstance(response.get("citations"), list) else None,
                    )
                )
        return run_rows, inputs

    rows, judge_inputs = run_once()
    pass_outcomes: list[list[bool]] = [[_case_passed(r)] for r in rows]
    for _trial in range(1, pass_k):
        trial_rows, _ = run_once()
        for index, row in enumerate(trial_rows):
            pass_outcomes[index].append(_case_passed(row))
    if pass_k == 1:
        pk = pass_pow_k(pass_outcomes)
        pk.update({"executed": True, "status": "single_run", "note": "k=1 为单次运行，未测多次稳定性"})
    else:
        pk = pass_pow_k(pass_outcomes)
        pk.update({
            "executed": True,
            "status": "ok",
            "note": "pass^k：每个用例 k 次独立运行全部通过才记该用例通过；逐次方差见 trial_variance",
        })
    pass_k_report = {"k": pass_k, **pk}

    summary = summarize_rows(rows, cases)
    cache_block = build_cache_block(cache_state, cache_observed)
    summary["cache_state"] = cache_block["declared"]
    summary["cache_observed_hits"] = cache_block["observed_hits"]
    calibration = calibration_status(calibration_path)

    ir_result: dict[str, Any]
    if with_ir:
        ir_result = evaluate_retrieval(load_gold(gold_path), retriever)
    else:
        ir_result = {
            "status": "not_run",
            "reason": "未启用 --with-ir（IR 评估需要可用的 Milvus/BGE 或注入 retriever）",
            "metrics": None,
        }

    judge_result: dict[str, Any]
    if with_judge:
        judge_results: list[dict[str, Any]] = []
        for index, (question, answer, contexts, citations) in enumerate(judge_inputs):
            result = judge_answer(
                question=question,
                answer=answer,
                contexts=contexts,
                citations=citations,
                llm_fn=llm_fn,
            )
            result["id"] = cases[index].get("id") if index < len(cases) else None
            judge_results.append(result)
        judge_result = {"status": "ok", "summary": aggregate_judge_results(judge_results), "results": judge_results}
    else:
        judge_result = {
            "status": "not_run",
            "reason": "未启用 --with-judge（LLM-as-Judge 默认关闭以控制成本）",
            "summary": None,
        }

    report: dict[str, Any] = {
        "summary": summary,
        "citation": summary.get("citation"),
        "ir": ir_result,
        "judge": judge_result,
        "pass_k": pass_k_report,
        "cache": cache_block,
        "rows": rows,
        "meta": {
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "cases_name": data.get("name", ""),
            "live_rerun": True,
            "schema_version": "p0-b09",
            "cache_state": cache_block["declared"],
            "cache": cache_block,
            "pass_k": pass_k,
            "judge_calibration": calibration,
            "versions": versions_block,
            "trace_linkage": {
                "fields": [
                    "trace_id",
                    "otel_trace_id",
                    "prompt_version",
                    "model_version",
                    "dataset_version",
                ],
                "description": (
                    "逐用例关联 trace_id / otel_trace_id 与 prompt/model/dataset 版本；"
                    "bad case → 用 trace 回放定位 → 修复 → 回归评估的关联标识在此打通"
                ),
            },
        },
    }
    if report_path is not None:
        report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return report
