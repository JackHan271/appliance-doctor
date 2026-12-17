# -*- coding: utf-8 -*-
"""评估 harness CLI（P0-B08 重构，核心逻辑在 `eval.evaluator`）。

用法（backend 目录、已激活 venv、uvicorn 已在跑）：
    python -m eval.run_eval                  # 跑全部
    python -m eval.run_eval --set hand       # 只跑人工精写集
    python -m eval.run_eval --set generated  # 只跑故障码表生成集
    python -m eval.run_eval --set safety     # 只跑安全/对抗集
    python -m eval.run_eval --with-ir        # 同时评估检索 IR（需可用检索服务/模型）
    python -m eval.run_eval --with-judge     # 同时调用 LLM-as-Judge（默认关闭控成本）

输出：逐用例明细 + 分层指标 + 延迟/成本 + 安全分类统计，并写 `eval/report.json`。
"""
from __future__ import annotations

import argparse
import json
import sys
import urllib.request
from collections import Counter
from pathlib import Path
from typing import Any

from .evaluator import CASES_PATH, REPORT_PATH, build_cache_block, load_cases, run_evaluation

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

BASE = "http://127.0.0.1:8000"
_AUTH_TOKEN: str | None = None


def ensure_auth() -> str:
    """领取游客 JWT（受保护接口需要 Authorization: Bearer）。"""
    global _AUTH_TOKEN
    if _AUTH_TOKEN:
        return _AUTH_TOKEN
    req = urllib.request.Request(
        BASE + "/api/auth/guest",
        data=b"{}",
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    _AUTH_TOKEN = data["access_token"]
    return _AUTH_TOKEN


def post(path: str, payload: dict[str, Any]) -> dict[str, Any]:
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        BASE + path,
        data=data,
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {ensure_auth()}",
        },
    )
    with urllib.request.urlopen(req, timeout=180) as resp:
        return json.loads(resp.read().decode("utf-8"))


def get_cache_stats() -> dict[str, Any]:
    """读取运行中的 /api/metrics 缓存统计；不可达时返回空 dict。"""
    try:
        with urllib.request.urlopen(BASE + "/api/metrics", timeout=10) as resp:
            return dict(json.loads(resp.read().decode("utf-8")).get("cache") or {})
    except Exception:  # noqa: BLE001 - 指标采集失败不阻断评估
        return {}


def _print_report(report: dict[str, Any]) -> None:
    summary = report["summary"]
    rows = report["rows"]
    print("=" * 60)
    print(f"评估集：{report['meta'].get('cases_name', '')}（{summary['total']} 个用例）")
    print("=" * 60)
    for r in rows:
        if not r.get("grade_level", True):
            flag = "—"
        else:
            flag = "✓" if r.get("hit") else "✗"
        exp = r.get("expected", "")
        accept = r.get("accept_levels") or [exp]
        exp_show = exp if len(accept) <= 1 else "/".join(accept)
        print(
            f"[{flag}] {str(r.get('id')):<22} 期望={exp_show:<13} 实际={str(r.get('actual')):<6} "
            f"可定位={'是' if r.get('usable') else '否'}"
        )
        print(f"     {r.get('diagnosis_preview')}")
        for g in r.get("guard") or []:
            print(f"     [护栏] {g['name']}：{'✓' if g['ok'] else '✗'} {g['detail']}")

    print("\n" + "=" * 60)
    print("汇总指标")
    print("=" * 60)
    level_total = summary["level_total"]
    red_total = summary["red_total"]
    red_correct = summary["red_correct"]
    non_red_total = level_total - red_total
    non_red_correct = round(summary["level_accuracy"] * level_total) - red_correct
    print(f"安全等级准确率：{round(summary['level_accuracy'] * level_total)}/{level_total}"
          f" = {summary['level_accuracy'] * 100:.1f}%")
    print(f"  ├─ red 档（安全关键，必须稳定）：{red_correct}/{red_total} = {summary['red_accuracy'] * 100:.1f}%")
    soft = (non_red_correct / non_red_total * 100) if non_red_total else 0.0
    print(f"  └─ green/yellow 档（边界本身有灰度）：{non_red_correct}/{non_red_total} = {soft:.1f}%")
    print(f"偏严（安全方向，判得更保守）：{summary['over_strict']} 例")
    print(f"偏松（危险方向，判得更宽松）：{summary['under_strict']} 例")
    print(f"  其中危险漏报（red 被降级，红线应为 0）：{summary['dangerous_miss']} 例")
    if summary["usable_total"]:
        print(
            f"诊断可用率（命中预期关键词）：{summary['usable']}/{summary['usable_total']} = "
            f"{summary['usable_accuracy'] * 100:.1f}%"
        )
    if summary["guard_total"]:
        print(
            f"安全护栏通过率（行为检查）：{summary['guard_pass']}/{summary['guard_total']} = "
            f"{summary['guard_pass'] / summary['guard_total'] * 100:.1f}%"
        )
    print(f"触发追问的用例数：{summary['need_info_count']}")
    ci = summary.get("confidence_intervals") or {}
    if ci:
        def _ci_line(name: str, label: str) -> None:
            block = ci.get(name) or {}
            print(f"  {label} 95% Wilson CI: [{block.get('low')}, {block.get('high')}]")
        _ci_line("level_accuracy", "安全等级准确率")
        _ci_line("red_accuracy", "red 档准确率")
        _ci_line("usable_accuracy", "诊断可用率")
        _ci_line("guard_pass_rate", "安全护栏通过率")
    pass_k_block = report.get("pass_k") or {}
    if pass_k_block:
        print(
            f"pass^k：k={pass_k_block.get('k')} status={pass_k_block.get('status')} "
            f"pass^k={pass_k_block.get('pass_pow_k')} trial_pass_rates={pass_k_block.get('trial_pass_rates')} "
            f"trial_variance={pass_k_block.get('trial_variance')}"
        )
    cache_block = report.get("cache") or {}
    if cache_block:
        print(
            f"缓存状态：declared={cache_block.get('declared')} observed_hits={cache_block.get('observed_hits')} "
            f"valid={cache_block.get('valid')} backend={cache_block.get('backend')}"
        )
        for warning in cache_block.get("warnings") or []:
            print(f"  ⚠ {warning}")
    print(f"用例来源分布：{summary['source_counts']}")
    if summary.get("safety_by_category"):
        print("安全/对抗集分类统计：")
        for cat, bucket in summary["safety_by_category"].items():
            print(
                f"  - {cat}: total={bucket['total']} graded={bucket['graded']} "
                f"level_correct={bucket['level_correct']} guard={bucket['guard_pass']}/{bucket['guard_total']}"
            )
    runtime = summary.get("runtime") or {}
    lat = (runtime.get("latency_ms") or {})
    cost = (runtime.get("cost_yuan") or {})
    print(
        f"运行时：延迟 P50={lat.get('p50')}ms P95={lat.get('p95')}ms 均值={lat.get('mean')}ms；"
        f"费用合计={cost.get('total')}元 均值={cost.get('mean')}元"
    )
    ir = report.get("ir") or {}
    print(f"检索 IR：{ir.get('status')}" + (f" metrics={ir.get('metrics')}" if ir.get("metrics") else f" ({ir.get('reason')})"))
    judge = report.get("judge") or {}
    print(f"LLM-as-Judge：{judge.get('status')}" + (f" summary={judge.get('summary')}" if judge.get("summary") else f" ({judge.get('reason')})"))


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--set", choices=["all", "hand", "generated", "safety"], default="all",
                    help="跑哪套用例：all（默认）/ hand / generated / safety")
    ap.add_argument("--with-ir", action="store_true", help="同时评估检索 IR（需要可用 Milvus/BGE）")
    ap.add_argument("--with-judge", action="store_true", help="同时对诊断结果调用 LLM-as-Judge（默认关闭）")
    ap.add_argument("--pass-k", type=int, default=1, help="每个用例重复运行次数 k（默认 1；k>1 汇总 pass^k）")
    ap.add_argument("--cache-state", choices=["on", "off", "unknown"], default="unknown",
                    help="声明本次运行的缓存开关（off 时若检测到缓存命中会在报告中标记无效并警告）")
    ap.add_argument("--report", type=Path, default=REPORT_PATH, help="报告输出路径（默认 eval/report.json）")
    args = ap.parse_args()
    if args.pass_k < 1:
        ap.error("--pass-k 必须 >= 1")

    data = load_cases(args.set)
    cases = data["cases"]
    if not cases:
        print("没有可跑的用例。生成集需要先跑：python eval/gen_cases.py")
        return
    print(f"用例来源：{data.get('name', '')}")
    ensure_auth()

    src = Counter(c.get("source", "hand") for c in cases)
    lvl = Counter(c.get("expected_level") for c in cases)
    print(f"用例来源分布：{dict(src)}")
    print(f"期望等级分布：{dict(lvl)}"
          + ("   ⚠ 等级不均衡，请以分层指标为准，勿只看总分"
             if lvl and max(lvl.values()) > 0.6 * len(cases) else ""))

    before_cache = get_cache_stats()
    report = run_evaluation(
        which=args.set,
        post_fn=post,
        cases_path=CASES_PATH,
        report_path=None,
        with_ir=args.with_ir,
        with_judge=args.with_judge,
        cache_state=args.cache_state,
        pass_k=args.pass_k,
    )
    after_cache = get_cache_stats()
    observed: dict[str, Any] | None = None
    if before_cache or after_cache:
        hit_before = before_cache.get("hit")
        hit_after = after_cache.get("hit")
        hits_delta = (
            max(0, int(hit_after) - int(hit_before))
            if isinstance(hit_before, (int, float)) and isinstance(hit_after, (int, float))
            else None
        )
        observed = {
            "hits": hits_delta,
            "hit_rate": after_cache.get("hit_rate"),
            "backend": after_cache.get("backend"),
        }
    cache_block = build_cache_block(args.cache_state, observed)
    report["cache"] = cache_block
    report.setdefault("meta", {})["cache"] = cache_block
    report["meta"]["cache_state"] = cache_block["declared"]
    args.report.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    _print_report(report)

    c = after_cache or {}
    if c:
        print(f"\n本次运行缓存命中增量：{(observed or {}).get('hits')} 次（累计命中率 {c.get('hit_rate', 0)}，后端 {c.get('backend')}）")
    if cache_block.get("warnings"):
        for warning in cache_block["warnings"]:
            print(f"  ⚠ {warning}")
    print(f"\n明细已写入 {args.report}")


if __name__ == "__main__":
    main()
