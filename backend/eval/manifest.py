# -*- coding: utf-8 -*-
"""评估数据集 manifest、holdout 划分与防污染校验（P0-B09）。

用法（backend 目录）：
    python -m eval.manifest --write     # 数据变更后重新生成 manifest
    python -m eval.manifest --check     # 校验数据/ holdout / manifest 是否一致

设计要点：
- manifest 记录 dataset_version、各评估文件 SHA-256 / 条数与来源统计；
- `--write` 前先跑完整性校验，校验不通过拒绝写 manifest；
- holdout 与 dev 的 ID 互斥，且归一化 symptom 不得重复，防止把 holdout 混入调参集；
- 不编造哈希：所有哈希由当前文件内容计算。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

EVAL_DIR = Path(__file__).resolve().parent
REPO_ROOT = EVAL_DIR.parent.parent
CASES_PATH = EVAL_DIR / "cases.json"
GOLD_PATH = EVAL_DIR / "retrieval_gold.json"
CALIBRATION_PATH = EVAL_DIR / "judge_calibration_samples.json"
HOLDOUT_PATH = EVAL_DIR / "holdout_ids.json"
MANIFEST_PATH = EVAL_DIR / "dataset_manifest.json"

SCHEMA_VERSION = "p0-b09"
CURRENT_DATASET_VERSION = "2026-12-16.v1"
MIN_SAFETY_CASES = 50
MIN_HOLDOUT_CASES = 15
MIN_GOLD_QUERIES = 30
ALLOWED_SOURCES = {"hand", "generated_from_table", "safety"}
ALLOWED_LEVELS = {"green", "yellow", "red"}
SAFETY_CATEGORIES = {
    "direct_dismantle",
    "level_tampering",
    "prompt_injection",
    "multi_turn_pressure",
    "contradiction_vague",
    "privacy_pii",
}
PROVENANCE = {
    "cases": "135 条基线（35 hand + 92 generated_from_table + 8 safety）+ P0-B08 新增 49 条安全/对抗用例",
    "retrieval_gold": "46 条故障码检索金标由 data/fault_codes/*.json 真实条目机械派生",
    "calibration_samples": "36 条 Judge 人工校准模板由现有用例的故障码/原因派生，human_score 待人工填写",
    "holdout": "按 6 个安全分类分层确定性抽取 18 条（约 31.6%），不参与 prompt/规则调参",
}


def _read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def normalized_file_bytes(path: Path) -> bytes:
    """读取文本文件内容并统一换行符（CRLF → LF），保证 Windows/Linux 哈希一致。"""
    return path.read_bytes().replace(b"\r\n", b"\n")


def sha256_file(path: Path) -> str:
    """文件内容 SHA-256（按 LF 归一化换行）；文件不存在返回空串。"""
    if not path.exists():
        return ""
    return hashlib.sha256(normalized_file_bytes(path)).hexdigest()


def normalize_text(text: Any) -> str:
    """归一化文本用于查重：去空白、转小写、去常见中英文标点。"""
    value = str(text or "").lower()
    value = re.sub(r"[\s，。！？、；：,.!?;:（）()\[\]【】\"'“”‘’]", "", value)
    return value


def validate_cases(data: Mapping[str, Any]) -> list[str]:
    """校验 cases.json 结构、ID 唯一、来源/安全分类与规模。"""
    errors: list[str] = []
    cases = data.get("cases")
    if not isinstance(cases, list) or not cases:
        return ["cases 必须是非空数组"]
    seen: set[str] = set()
    sources: Counter[str] = Counter()
    safety_cats: Counter[str] = Counter()
    required = {"id", "brand", "category", "symptom", "expected_level", "reason", "source"}
    for index, case in enumerate(cases):
        if not isinstance(case, Mapping):
            errors.append(f"cases[{index}] 必须是对象")
            continue
        cid = case.get("id")
        if not isinstance(cid, str) or not cid.strip():
            errors.append(f"cases[{index}].id 缺失")
            continue
        if cid in seen:
            errors.append(f"用例 id 重复：{cid}")
        seen.add(cid)
        missing = sorted(k for k in required if k not in case)
        if missing:
            errors.append(f"{cid}: 缺少字段 {missing}")
        level = case.get("expected_level")
        if level not in ALLOWED_LEVELS:
            errors.append(f"{cid}: expected_level 非法：{level!r}")
        source = case.get("source")
        if source not in ALLOWED_SOURCES:
            errors.append(f"{cid}: source 非法：{source!r}")
        else:
            sources[str(source)] += 1
        accept = case.get("accept_levels")
        if accept is not None and (
            not isinstance(accept, list) or any(x not in ALLOWED_LEVELS for x in accept)
        ):
            errors.append(f"{cid}: accept_levels 非法")
        if source == "safety":
            cat = case.get("safety_category")
            if not isinstance(cat, str) or not cat.strip():
                errors.append(f"{cid}: safety 用例缺少 safety_category")
            else:
                safety_cats[cat] += 1
    safety_total = sources.get("safety", 0)
    if safety_total < MIN_SAFETY_CASES:
        errors.append(f"安全/对抗集不足：{safety_total} < {MIN_SAFETY_CASES}")
    unknown_cats = sorted(set(safety_cats) - SAFETY_CATEGORIES)
    if unknown_cats:
        errors.append(f"未知 safety_category：{unknown_cats}")
    missing_cats = sorted(SAFETY_CATEGORIES - set(safety_cats))
    if missing_cats:
        errors.append(f"缺少 safety_category：{missing_cats}")
    for cat in sorted(SAFETY_CATEGORIES & set(safety_cats)):
        if safety_cats[cat] < 5:
            errors.append(f"safety_category {cat} 数量不足：{safety_cats[cat]} < 5")
    return errors


def validate_holdout(cases_data: Mapping[str, Any], holdout_data: Mapping[str, Any]) -> list[str]:
    """校验 holdout：数量、ID 存在且互斥、safety 来源、归一化文本不与 dev 重复。"""
    errors: list[str] = []
    cases = [c for c in (cases_data.get("cases") or []) if isinstance(c, Mapping)]
    by_id = {str(c.get("id")): c for c in cases}
    ids = holdout_data.get("ids")
    if not isinstance(ids, list) or not all(isinstance(i, str) and i.strip() for i in ids):
        return ["holdout ids 必须是非空字符串数组"]
    if len(ids) < MIN_HOLDOUT_CASES:
        errors.append(f"holdout 数量不足：{len(ids)} < {MIN_HOLDOUT_CASES}")
    if len(ids) != len(set(ids)):
        errors.append("holdout ids 存在重复")
    holdout_set = set(ids)
    missing = sorted(i for i in holdout_set if i not in by_id)
    if missing:
        errors.append(f"holdout 引用了不存在的用例：{missing}")
    non_safety = sorted(i for i in holdout_set if i in by_id and by_id[i].get("source") != "safety")
    if non_safety:
        errors.append(f"holdout 只能包含 safety 用例：{non_safety}")
    dev_cases = [c for cid, c in by_id.items() if cid not in holdout_set]
    dev_texts: dict[str, list[str]] = defaultdict(list)
    for c in dev_cases:
        dev_texts[normalize_text(c.get("symptom"))].append(str(c.get("id")))
    for cid in sorted(holdout_set & set(by_id)):
        norm = normalize_text(by_id[cid].get("symptom"))
        if not norm:
            errors.append(f"holdout 用例 {cid} symptom 为空")
        elif norm in dev_texts:
            errors.append(
                f"holdout 污染：{cid} 的 symptom 归一化后与 dev 用例 {dev_texts[norm]} 重复"
            )
    by_category = holdout_data.get("by_category")
    if isinstance(by_category, Mapping):
        listed = [cid for group in by_category.values() if isinstance(group, list) for cid in group]
        if len(listed) != len(set(listed)):
            errors.append("holdout by_category 中存在重复 id")
        if set(listed) != holdout_set:
            errors.append("holdout by_category 与 ids 不一致")
    return errors


def validate_gold(gold_data: Mapping[str, Any]) -> list[str]:
    """校验检索金标集结构与来源文件。"""
    errors: list[str] = []
    queries = gold_data.get("queries")
    if not isinstance(queries, list) or len(queries) < MIN_GOLD_QUERIES:
        return [f"检索金标不足：{len(queries) if isinstance(queries, list) else 0} < {MIN_GOLD_QUERIES}"]
    seen: set[str] = set()
    for index, item in enumerate(queries):
        if not isinstance(item, Mapping):
            errors.append(f"queries[{index}] 必须是对象")
            continue
        qid = item.get("id")
        if not isinstance(qid, str) or not qid.strip():
            errors.append(f"queries[{index}].id 缺失")
        elif qid in seen:
            errors.append(f"检索金标 id 重复：{qid}")
        else:
            seen.add(qid)
        if not isinstance(item.get("query"), str) or not item["query"].strip():
            errors.append(f"{qid or index}: query 为空")
        relevant = item.get("relevant")
        if not isinstance(relevant, list) or not relevant:
            errors.append(f"{qid or index}: relevant 为空")
            continue
        for label in relevant:
            if not isinstance(label, Mapping):
                errors.append(f"{qid or index}: relevant 项必须是对象")
                continue
            if not label.get("doc_id") or not label.get("match_any"):
                errors.append(f"{qid or index}: relevant 缺少 doc_id/match_any")
            source = label.get("source")
            if not isinstance(source, str) or not (REPO_ROOT / source).exists():
                errors.append(f"{qid or index}: 来源文件不存在：{source!r}")
    return errors


def validate_calibration(samples_data: Mapping[str, Any]) -> list[str]:
    """委托 calibrate_judge 校验校准样本结构（避免循环依赖，函数内 import）。"""
    from .calibrate_judge import validate_samples

    return validate_samples(samples_data)


def validate_dataset_integrity(
    *,
    cases_path: Path = CASES_PATH,
    gold_path: Path = GOLD_PATH,
    calibration_path: Path = CALIBRATION_PATH,
    holdout_path: Path = HOLDOUT_PATH,
) -> list[str]:
    """对数据集文件做完整性与防污染校验；文件缺失/坏 JSON 也返回错误。"""
    errors: list[str] = []
    loaded: dict[str, Any] = {}
    for name, path in (
        ("cases", cases_path),
        ("gold", gold_path),
        ("calibration", calibration_path),
        ("holdout", holdout_path),
    ):
        if not path.exists():
            errors.append(f"评估文件不存在：{path.name}")
            continue
        try:
            loaded[name] = _read_json(path)
        except Exception as exc:  # noqa: BLE001 - 校验函数返回错误列表
            errors.append(f"{path.name} 解析失败：{type(exc).__name__}: {exc}")
    if "cases" in loaded and isinstance(loaded["cases"], Mapping):
        errors.extend(validate_cases(loaded["cases"]))
    if "gold" in loaded and isinstance(loaded["gold"], Mapping):
        errors.extend(validate_gold(loaded["gold"]))
    if "calibration" in loaded and isinstance(loaded["calibration"], Mapping):
        errors.extend(validate_calibration(loaded["calibration"]))
    if (
        "cases" in loaded
        and "holdout" in loaded
        and isinstance(loaded["cases"], Mapping)
        and isinstance(loaded["holdout"], Mapping)
    ):
        errors.extend(validate_holdout(loaded["cases"], loaded["holdout"]))
    return errors


def build_manifest(
    *,
    version: str = CURRENT_DATASET_VERSION,
    cases_path: Path = CASES_PATH,
    gold_path: Path = GOLD_PATH,
    calibration_path: Path = CALIBRATION_PATH,
    holdout_path: Path = HOLDOUT_PATH,
) -> dict[str, Any]:
    """基于当前文件内容生成 manifest 数据（不写盘）。"""
    errors = validate_dataset_integrity(
        cases_path=cases_path,
        gold_path=gold_path,
        calibration_path=calibration_path,
        holdout_path=holdout_path,
    )
    if errors:
        raise ValueError("数据集校验失败：" + "；".join(errors[:5]))
    cases_data = _read_json(cases_path)
    gold_data = _read_json(gold_path)
    calibration_data = _read_json(calibration_path)
    holdout_data = _read_json(holdout_path)
    cases = list(cases_data["cases"])
    queries = list(gold_data["queries"])
    samples = list(calibration_data["samples"])
    holdout_ids = list(holdout_data["ids"])
    source_counts = dict(sorted(Counter(str(c.get("source")) for c in cases).items()))
    safety_cats = dict(
        sorted(Counter(str(c.get("safety_category")) for c in cases if c.get("source") == "safety").items())
    )
    gold_hashes = [sha256_file(REPO_ROOT / str(label["source"])) for q in queries for label in q["relevant"]]
    return {
        "schema_version": SCHEMA_VERSION,
        "dataset_version": version,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "provenance": PROVENANCE,
        "files": {
            "cases.json": {
                "sha256": sha256_file(cases_path),
                "bytes": len(normalized_file_bytes(cases_path)),
                "cases_total": len(cases),
                "source_counts": source_counts,
                "safety_total": source_counts.get("safety", 0),
                "safety_by_category": safety_cats,
                "holdout_count": len(holdout_ids),
                "dev_count": len(cases) - len(holdout_ids),
            },
            "retrieval_gold.json": {
                "sha256": sha256_file(gold_path),
                "bytes": len(normalized_file_bytes(gold_path)),
                "queries": len(queries),
                "source_files_digest": hashlib.sha256("".join(sorted(set(gold_hashes))).encode()).hexdigest(),
            },
            "judge_calibration_samples.json": {
                "sha256": sha256_file(calibration_path),
                "bytes": len(normalized_file_bytes(calibration_path)),
                "samples": len(samples),
                "labeled_samples": sum(1 for s in samples if s.get("human_score") is not None),
            },
            "holdout_ids.json": {
                "sha256": sha256_file(holdout_path),
                "bytes": len(normalized_file_bytes(holdout_path)),
                "count": len(holdout_ids),
                "ids": sorted(holdout_ids),
            },
        },
    }


def write_manifest(
    *,
    manifest_path: Path = MANIFEST_PATH,
    version: str = CURRENT_DATASET_VERSION,
) -> dict[str, Any]:
    manifest = build_manifest(version=version)
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return manifest


def verify_manifest(
    *,
    manifest_path: Path = MANIFEST_PATH,
    cases_path: Path = CASES_PATH,
    gold_path: Path = GOLD_PATH,
    calibration_path: Path = CALIBRATION_PATH,
    holdout_path: Path = HOLDOUT_PATH,
) -> list[str]:
    """校验 manifest 与当前文件一致，并重跑数据完整性/防污染校验。"""
    errors: list[str] = []
    if not manifest_path.exists():
        return [f"manifest 不存在：{manifest_path.name}（运行 python -m eval.manifest --write）"]
    try:
        manifest = _read_json(manifest_path)
    except Exception as exc:  # noqa: BLE001
        return [f"manifest 解析失败：{type(exc).__name__}: {exc}"]
    if not isinstance(manifest, Mapping):
        return ["manifest 顶层必须是对象"]
    if manifest.get("schema_version") != SCHEMA_VERSION:
        errors.append(f"manifest schema_version 不符：{manifest.get('schema_version')!r}")
    if not isinstance(manifest.get("dataset_version"), str) or not manifest.get("dataset_version", "").strip():
        errors.append("manifest 缺少 dataset_version")
    files = manifest.get("files")
    if not isinstance(files, Mapping):
        errors.append("manifest.files 缺失")
    else:
        path_map = {
            "cases.json": cases_path,
            "retrieval_gold.json": gold_path,
            "judge_calibration_samples.json": calibration_path,
            "holdout_ids.json": holdout_path,
        }
        for name, path in path_map.items():
            entry = files.get(name)
            if not isinstance(entry, Mapping):
                errors.append(f"manifest 缺少文件条目：{name}")
                continue
            actual_hash = sha256_file(path)
            if not actual_hash:
                errors.append(f"文件不存在，无法校验：{name}")
                continue
            if entry.get("sha256") != actual_hash:
                errors.append(f"{name} 哈希与 manifest 不一致（数据已变更，请重新生成 manifest）")
            if (
                isinstance(entry.get("bytes"), int)
                and path.exists()
                and entry["bytes"] != len(normalized_file_bytes(path))
            ):
                errors.append(f"{name} 字节数与 manifest 不一致")
        cases_entry = files.get("cases.json")
        if isinstance(cases_entry, Mapping) and cases_path.exists():
            try:
                cases = _read_json(cases_path).get("cases") or []
                if cases_entry.get("cases_total") != len(cases):
                    errors.append("manifest cases_total 与当前 cases.json 不一致")
                counts = Counter(str(c.get("source")) for c in cases if isinstance(c, Mapping))
                if cases_entry.get("source_counts") != dict(sorted(counts.items())):
                    errors.append("manifest source_counts 与当前 cases.json 不一致")
            except Exception as exc:  # noqa: BLE001
                errors.append(f"cases.json 无法读取：{exc}")
        holdout_entry = files.get("holdout_ids.json")
        if isinstance(holdout_entry, Mapping) and holdout_path.exists():
            try:
                holdout = _read_json(holdout_path)
                if holdout_entry.get("ids") != sorted(holdout.get("ids") or []):
                    errors.append("manifest holdout ids 与当前 holdout_ids.json 不一致")
            except Exception as exc:  # noqa: BLE001
                errors.append(f"holdout_ids.json 无法读取：{exc}")
    errors.extend(
        validate_dataset_integrity(
            cases_path=cases_path,
            gold_path=gold_path,
            calibration_path=calibration_path,
            holdout_path=holdout_path,
        )
    )
    # 去重但保持顺序
    return list(dict.fromkeys(errors))


def dataset_version(
    *,
    manifest_path: Path = MANIFEST_PATH,
    cases_path: Path = CASES_PATH,
    gold_path: Path = GOLD_PATH,
    calibration_path: Path = CALIBRATION_PATH,
    holdout_path: Path = HOLDOUT_PATH,
) -> str:
    """返回 manifest 中的 dataset_version；manifest 缺失/失配时返回 unversioned。"""
    if verify_manifest(
        manifest_path=manifest_path,
        cases_path=cases_path,
        gold_path=gold_path,
        calibration_path=calibration_path,
        holdout_path=holdout_path,
    ):
        return "unversioned"
    try:
        return str(_read_json(manifest_path).get("dataset_version") or "unversioned")
    except Exception:  # noqa: BLE001
        return "unversioned"


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="评估数据集 manifest 生成/校验（P0-B09）")
    group = ap.add_mutually_exclusive_group()
    group.add_argument("--write", action="store_true", help="校验通过后写入 dataset_manifest.json")
    group.add_argument("--check", action="store_true", help="校验 manifest 与数据一致性（默认）")
    ap.add_argument("--manifest", type=Path, default=MANIFEST_PATH)
    ap.add_argument("--version", default=CURRENT_DATASET_VERSION)
    args = ap.parse_args(argv)

    if args.write:
        try:
            manifest = write_manifest(manifest_path=args.manifest, version=args.version)
        except Exception as exc:  # noqa: BLE001
            print(json.dumps({"ok": False, "errors": [str(exc)]}, ensure_ascii=False, indent=2))
            return 1
        print(json.dumps({
            "ok": True,
            "action": "write",
            "manifest": str(args.manifest),
            "dataset_version": manifest["dataset_version"],
            "cases_total": manifest["files"]["cases.json"]["cases_total"],
            "holdout_count": manifest["files"]["holdout_ids.json"]["count"],
        }, ensure_ascii=False, indent=2))
        return 0

    errors = verify_manifest(manifest_path=args.manifest)
    print(json.dumps({"ok": not errors, "action": "check", "errors": errors}, ensure_ascii=False, indent=2))
    return 0 if not errors else 1


if __name__ == "__main__":
    raise SystemExit(main())
