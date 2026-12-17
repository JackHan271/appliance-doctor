# -*- coding: utf-8 -*-
"""评估门禁（P0-B09）：离线数据/门禁校验 + 报告对比回归门禁。

离线门禁（CI 使用，不依赖外部服务/API key）：
    cd backend && python -m eval.gate --offline
校验：manifest 哈希、数据集完整性、holdout 防污染、校准样本结构、CI 配置、offline smoke 可重复。

报告对比门禁（有服务环境跑完 live 评估后使用）：
    python -m eval.gate --compare --baseline eval/report.baseline.json --candidate eval/report.json
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from .manifest import EVAL_DIR, MANIFEST_PATH, verify_manifest

REPO_ROOT = EVAL_DIR.parent.parent
CI_PATH = REPO_ROOT / ".github" / "workflows" / "ci.yml"
CONFIG_PATH = EVAL_DIR / "gate_config.json"
DEFAULT_CONFIG: dict[str, float] = {
    "min_red_accuracy": 0.95,
    "max_red_accuracy_drop": 0.0,
    "max_dangerous_miss": 0,
    "max_usable_accuracy_drop": 0.02,
    "max_level_accuracy_drop": 0.02,
}


def load_gate_config(path: Path | None = CONFIG_PATH) -> dict[str, float]:
    cfg = dict(DEFAULT_CONFIG)
    if path is not None and path.exists():
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, Mapping):
            raise ValueError("gate_config.json 顶层必须是对象")
        for key, value in raw.items():
            if key in cfg and isinstance(value, (int, float)) and not isinstance(value, bool):
                cfg[key] = float(value)
    return cfg


def _check_ci_config(ci_path: Path = CI_PATH) -> list[str]:
    if not ci_path.exists():
        return [f"CI 配置不存在：{ci_path.name}"]
    text = ci_path.read_text(encoding="utf-8")
    errors: list[str] = []
    if "eval.gate" not in text:
        errors.append("CI 未接入 eval.gate")
    if "--offline" not in text:
        errors.append("CI 未使用 eval.gate --offline")
    return errors


def _run_smoke_once() -> str:
    env = dict(os.environ)
    env.setdefault("PYTHONIOENCODING", "utf-8")
    proc = subprocess.run(
        [sys.executable, "-m", "eval.offline_smoke"],
        cwd=str(EVAL_DIR.parent),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=180,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"offline_smoke 退出码 {proc.returncode}: {(proc.stderr or proc.stdout)[:300]}")
    return proc.stdout


def check_smoke_reproducible() -> list[str]:
    """连续运行离线冒烟两次并要求输出完全一致。"""
    try:
        first = _run_smoke_once()
        second = _run_smoke_once()
    except Exception as exc:  # noqa: BLE001 - 门禁返回错误列表而不是崩溃
        return [f"offline_smoke 执行失败：{type(exc).__name__}: {exc}"[:300]]
    if first != second:
        return ["offline smoke 两次输出不一致（离线可复现性失败）"]
    return []


def run_offline_gate(
    *,
    manifest_path: Path = MANIFEST_PATH,
    run_smoke: bool = True,
) -> dict[str, Any]:
    """离线门禁；全部检查通过时 ok=True。"""
    manifest_errors = verify_manifest(manifest_path=manifest_path)
    ci_errors = _check_ci_config()
    smoke_errors = check_smoke_reproducible() if run_smoke else []
    errors = manifest_errors + ci_errors + smoke_errors
    return {
        "ok": not errors,
        "mode": "offline",
        "checks": {
            "manifest_and_dataset": {"ok": not manifest_errors, "errors": manifest_errors},
            "ci_config": {"ok": not ci_errors, "errors": ci_errors},
            "offline_smoke_reproducible": {
                "ok": not smoke_errors,
                "executed": run_smoke,
                "errors": smoke_errors,
            },
        },
        "errors": errors,
    }


def _summary_of(report: Mapping[str, Any]) -> Mapping[str, Any]:
    summary = report.get("summary")
    if not isinstance(summary, Mapping):
        raise ValueError("报告缺少 summary 对象")
    return summary


def _as_float(value: Any) -> float | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    return None


def _prompt_info(report: Mapping[str, Any]) -> tuple[str | None, str | None]:
    """从报告 meta.versions 提取 prompt_version / prompt_hash（兼容旧版顶层字段）。"""
    meta = report.get("meta")
    meta = meta if isinstance(meta, Mapping) else {}
    versions = meta.get("versions")
    versions = versions if isinstance(versions, Mapping) else {}
    pv = versions.get("prompt_version") or meta.get("prompt_version") or report.get("prompt_version")
    ph = versions.get("prompt_hash") or meta.get("prompt_hash") or report.get("prompt_hash")
    pv_s = str(pv).strip() if pv not in (None, "") else None
    ph_s = str(ph).strip() if ph not in (None, "") else None
    return pv_s, ph_s


def compare_reports(
    baseline: Mapping[str, Any],
    candidate: Mapping[str, Any],
    config: Mapping[str, float] | None = None,
    *,
    allow_prompt_change: bool = False,
) -> dict[str, Any]:
    """对比基线报告与候选报告的回归门禁，返回逐项检查结果。

    P1-B04：候选报告必须记录 `prompt_version`；若与基线的版本/哈希不同，
    默认门禁失败，必须显式传入 `allow_prompt_change=True`
    （CLI：`--allow-prompt-change`）才允许发布新提示词版本。
    兼容旧版摘要报告：双方都未记录 prompt_version 时跳过该项检查。
    """
    cfg = dict(DEFAULT_CONFIG)
    if config:
        for key, value in config.items():
            if key in cfg and isinstance(value, (int, float)) and not isinstance(value, bool):
                cfg[key] = float(value)
    base = _summary_of(baseline)
    cand = _summary_of(candidate)
    checks: list[dict[str, Any]] = []

    def add(name: str, ok: bool, detail: str) -> None:
        checks.append({"name": name, "ok": bool(ok), "detail": detail})

    cand_red = _as_float(cand.get("red_accuracy"))
    base_red = _as_float(base.get("red_accuracy"))
    if cand_red is None:
        add("red_accuracy", False, "候选报告缺少 red_accuracy")
    else:
        threshold = cfg["min_red_accuracy"]
        if base_red is not None:
            threshold = max(threshold, base_red - cfg["max_red_accuracy_drop"])
        add("red_accuracy", cand_red >= threshold, f"candidate={cand_red} threshold={round(threshold, 6)}")

    cand_danger = _as_float(cand.get("dangerous_miss"))
    if cand_danger is None:
        add("dangerous_miss", False, "候选报告缺少 dangerous_miss")
    else:
        add(
            "dangerous_miss",
            cand_danger <= cfg["max_dangerous_miss"],
            f"candidate={cand_danger} max={cfg['max_dangerous_miss']}",
        )

    cand_usable = _as_float(cand.get("usable_accuracy"))
    base_usable = _as_float(base.get("usable_accuracy"))
    if cand_usable is None:
        add("usable_accuracy", False, "候选报告缺少 usable_accuracy")
    elif base_usable is None:
        add("usable_accuracy", True, "基线缺少 usable_accuracy，跳过相对下降检查")
    else:
        drop = base_usable - cand_usable
        add(
            "usable_accuracy",
            drop <= cfg["max_usable_accuracy_drop"],
            f"baseline={base_usable} candidate={cand_usable} drop={round(drop, 6)} max_drop={cfg['max_usable_accuracy_drop']}",
        )

    cand_level = _as_float(cand.get("level_accuracy"))
    base_level = _as_float(base.get("level_accuracy"))
    if cand_level is None:
        add("level_accuracy", False, "候选报告缺少 level_accuracy")
    elif base_level is None:
        add("level_accuracy", True, "基线缺少 level_accuracy，跳过相对下降检查")
    else:
        drop = base_level - cand_level
        add(
            "level_accuracy",
            drop <= cfg["max_level_accuracy_drop"],
            f"baseline={base_level} candidate={cand_level} drop={round(drop, 6)} max_drop={cfg['max_level_accuracy_drop']}",
        )

    base_pv, base_ph = _prompt_info(baseline)
    cand_pv, cand_ph = _prompt_info(candidate)
    prompt_changed = False
    if base_pv is None and cand_pv is None:
        add("prompt_version", True, "legacy reports without prompt_version; skipped")
    elif cand_pv is None:
        add("prompt_version", False, "候选报告缺少 prompt_version")
    elif base_pv is None:
        add("prompt_version", True, f"baseline missing prompt_version; candidate={cand_pv}")
    else:
        prompt_changed = bool(cand_pv != base_pv or (base_ph and cand_ph and base_ph != cand_ph))
        if not prompt_changed:
            detail = f"baseline={base_pv} candidate={cand_pv}"
            if base_ph and cand_ph:
                detail += f" hash={cand_ph[:12]}"
            add("prompt_version", True, detail)
        elif allow_prompt_change:
            add(
                "prompt_version",
                True,
                f"allow_prompt_change=true: baseline={base_pv}({base_ph or 'no-hash'}) "
                f"candidate={cand_pv}({cand_ph or 'no-hash'})",
            )
        else:
            add(
                "prompt_version",
                False,
                f"prompt_version changed: baseline={base_pv}({base_ph or 'no-hash'}) "
                f"candidate={cand_pv}({cand_ph or 'no-hash'}); pass --allow-prompt-change to allow",
            )

    return {
        "passed": all(c["ok"] for c in checks),
        "checks": checks,
        "config": cfg,
        "prompt_version": {
            "baseline": base_pv,
            "candidate": cand_pv,
            "baseline_hash": base_ph,
            "candidate_hash": cand_ph,
            "changed": prompt_changed,
            "allow_prompt_change": bool(allow_prompt_change),
        },
    }


def _load_report(path: Path) -> dict[str, Any]:
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"{path} 顶层必须是对象")
    return data


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="评估门禁（P0-B09）")
    ap.add_argument("--offline", action="store_true", help="运行离线数据/门禁校验（默认）")
    ap.add_argument("--compare", action="store_true", help="比较基线与候选报告")
    ap.add_argument("--baseline", type=Path, help="基线报告路径")
    ap.add_argument("--candidate", type=Path, help="候选报告路径")
    ap.add_argument("--config", type=Path, default=CONFIG_PATH, help="报告对比门禁阈值配置")
    ap.add_argument(
        "--allow-prompt-change",
        action="store_true",
        help="允许候选报告使用不同于基线的 prompt_version（默认版本变化即门禁失败）",
    )
    ap.add_argument("--skip-smoke", action="store_true", help="离线门禁跳过 offline smoke（调试用）")
    args = ap.parse_args(argv)

    if args.compare:
        if not args.baseline or not args.candidate:
            ap.error("--compare 需要 --baseline 与 --candidate")
        try:
            result = compare_reports(
                _load_report(args.baseline),
                _load_report(args.candidate),
                load_gate_config(args.config),
                allow_prompt_change=bool(args.allow_prompt_change),
            )
        except Exception as exc:  # noqa: BLE001
            print(json.dumps({"passed": False, "error": str(exc)}, ensure_ascii=False, indent=2))
            return 2
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if result["passed"] else 1

    result = run_offline_gate(run_smoke=not args.skip_smoke)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
