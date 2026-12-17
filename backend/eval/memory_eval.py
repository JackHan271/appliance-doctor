# -*- coding: utf-8 -*-
"""长期记忆离线评测（P1-B05）。

使用临时 SQLite 实际执行 repositories/services/memory 逻辑（不依赖 LLM/外部服务），
覆盖：写入/召回、同 key 更新、批内去重、跨用户隔离、单条删除/清空鉴权、TTL 清理、
超量淘汰、非法项过滤、PII 不落库、单次抽取上限与空输入 no-op。

用法（backend 目录）：
    python -m eval.memory_eval --offline
    python -m eval.memory_eval --offline --report eval/memory_report.json
"""
from __future__ import annotations

import argparse
import json
import sys
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from sqlalchemy import create_engine, func
from sqlalchemy.orm import Session, sessionmaker

from app.config import settings
from app.core.errors import AppError, ErrorCode
from app.db import Base, UserMemory
from app.services import memory as memory_service

EVAL_DIR = Path(__file__).resolve().parent
CASES_PATH = EVAL_DIR / "memory_cases.json"
DEFAULT_REPORT_PATH = EVAL_DIR / "memory_report.json"


@contextmanager
def _override_settings(**values: Any) -> Iterator[None]:
    old = {key: getattr(settings, key) for key in values}
    try:
        for key, value in values.items():
            setattr(settings, key, value)
        yield
    finally:
        for key, value in old.items():
            setattr(settings, key, value)


def _add(checks: list[dict[str, Any]], name: str, ok: bool, detail: str = "") -> None:
    checks.append({"name": name, "ok": bool(ok), "detail": detail})


def _as_map(items: list[dict[str, Any]]) -> dict[str, str]:
    return {str(item.get("key")): str(item.get("value")) for item in items}


def _total_rows(db: Session, user_id: str | None = None) -> int:
    query = db.query(func.count(UserMemory.id))
    if user_id is not None:
        query = query.filter(UserMemory.user_id == user_id)
    return int(query.scalar() or 0)


def _backdate(db: Session, user_id: str, key: str, when: datetime) -> None:
    db.query(UserMemory).filter(
        UserMemory.user_id == user_id, UserMemory.key == key
    ).update({UserMemory.updated_at: when}, synchronize_session=False)
    db.commit()


def _run_case(case: dict[str, Any], db: Session, now: datetime) -> list[dict[str, Any]]:
    kind = str(case.get("kind") or "")
    checks: list[dict[str, Any]] = []

    if kind == "write_recall":
        user = str(case["user"])
        saved, _ = memory_service.apply_items(db, user, case.get("items") or [])
        loaded = _as_map(memory_service.list_items(db, user, limit=100))
        expect = dict(case.get("expect") or {})
        _add(checks, "saved_count", saved == len(expect), f"saved={saved}")
        _add(
            checks,
            "recalled_values",
            all(loaded.get(k) == v for k, v in expect.items()),
            "expected memories recalled via list_items",
        )
        return checks

    if kind == "update_conflict":
        user = str(case["user"])
        for step in case.get("steps") or []:
            memory_service.apply_items(db, user, step)
        loaded = _as_map(memory_service.list_items(db, user, limit=100))
        expect = dict(case.get("expect") or {})
        _add(
            checks,
            "updated_values",
            all(loaded.get(k) == v for k, v in expect.items()),
            "same-key upsert overwrote old values",
        )
        _add(
            checks,
            "row_count",
            len(loaded) == int(case.get("expect_total", len(expect))),
            f"total={len(loaded)}",
        )
        return checks

    if kind == "batch_dedupe":
        user = str(case["user"])
        saved, stats = memory_service.apply_items(db, user, case.get("items") or [])
        loaded = _as_map(memory_service.list_items(db, user, limit=100))
        expect = dict(case.get("expect") or {})
        _add(checks, "saved_once", saved == 1, f"saved={saved}")
        _add(checks, "duplicates_counted", stats.get("duplicates", 0) >= 1, "duplicate keys in batch")
        _add(
            checks,
            "last_wins",
            all(loaded.get(k) == v for k, v in expect.items()),
            "later duplicate value won",
        )
        _add(
            checks,
            "row_count",
            len(loaded) == int(case.get("expect_total", len(expect))),
            f"total={len(loaded)}",
        )
        return checks

    if kind == "cross_user":
        user_a, user_b = str(case["user_a"]), str(case["user_b"])
        memory_service.apply_items(db, user_a, case.get("items_a") or [])
        memory_service.apply_items(db, user_b, case.get("items_b") or [])
        loaded_a = _as_map(memory_service.list_items(db, user_a, limit=100))
        loaded_b = _as_map(memory_service.list_items(db, user_b, limit=100))
        expect_a = dict(case.get("expect_a") or {})
        expect_b = dict(case.get("expect_b") or {})
        _add(checks, "user_a_visible", loaded_a == expect_a, "user A sees only own memories")
        _add(checks, "user_b_visible", loaded_b == expect_b, "user B sees only own memories")
        _add(
            checks,
            "no_cross_user_leak",
            not (set(loaded_a) - set(expect_a)) and not (set(loaded_b) - set(expect_b)),
            "no key from another user leaked",
        )
        return checks

    if kind == "cross_user_delete":
        user_a, user_b = str(case["user_a"]), str(case["user_b"])
        key_a = str(case["key_a"])
        key_b = str(case.get("key_b") or key_a)
        memory_service.apply_items(db, user_a, [{"key": key_a, "value": case["value_a"], "category": "fact"}])
        memory_service.apply_items(db, user_b, [{"key": key_b, "value": case["value_b"], "category": "fact"}])
        rejected = False
        try:
            memory_service.delete_item(db, user_b, key_a)
        except AppError as exc:
            rejected = exc.status_code == 404 and exc.code == ErrorCode.NOT_FOUND
        _add(checks, "delete_other_rejected", rejected, "cross-user delete returned NOT_FOUND")
        loaded_a = _as_map(memory_service.list_items(db, user_a, limit=100))
        loaded_b = _as_map(memory_service.list_items(db, user_b, limit=100))
        _add(checks, "user_a_preserved", loaded_a.get(key_a) == case["value_a"], "user A memory intact")
        _add(checks, "user_b_preserved", loaded_b.get(key_b) == case["value_b"], "user B memory intact")
        return checks

    if kind == "ttl_cleanup":
        user = str(case["user"])
        ttl_days = int(case.get("ttl_days", 30))
        stale_age = int(case.get("stale_age_days", 45))
        fresh, stale = dict(case["fresh"]), dict(case["stale"])
        with _override_settings(memory_ttl_days=ttl_days):
            # 先写 fresh（now），再以更早时间写 stale，避免写入 fresh 时触发清理把 stale 提前删掉
            memory_service.apply_items(db, user, [fresh], now=now)
            memory_service.apply_items(
                db, user, [stale], now=now - timedelta(days=stale_age)
            )
            loaded = _as_map(memory_service.list_items(db, user, limit=100))
            _add(checks, "stale_hidden", stale["key"] not in loaded, "expired memory filtered from recall")
            _add(checks, "fresh_visible", loaded.get(fresh["key"]) == fresh["value"], "fresh memory recalled")
            deleted = memory_service.cleanup_expired(db, user_id=user, now=now)
            _add(checks, "cleanup_deleted_stale", deleted == 1, f"cleanup_deleted={deleted}")
            remain = _as_map(memory_service.list_items(db, user, limit=100))
            _add(checks, "fresh_retained", remain == {fresh["key"]: fresh["value"]}, "fresh kept after cleanup")
            _add(checks, "db_row_count", _total_rows(db, user) == 1, f"rows={_total_rows(db, user)}")
        return checks

    if kind == "eviction":
        user = str(case["user"])
        max_per_user = int(case.get("max_per_user", 2))
        with _override_settings(memory_max_per_user=max_per_user, memory_ttl_days=0):
            for i, item in enumerate(case.get("items") or []):
                memory_service.apply_items(
                    db, user, [item], now=now + timedelta(minutes=i), max_per_user=max_per_user
                )
            loaded = _as_map(memory_service.list_items(db, user, limit=100))
            expect_keys = list(case.get("expect_keys") or [])
            _add(checks, "kept_newest", sorted(loaded) == sorted(expect_keys), f"kept={sorted(loaded)}")
            _add(checks, "row_count_within_max", len(loaded) == max_per_user, f"rows={len(loaded)}")
        return checks

    if kind == "invalid_filter":
        user = str(case["user"])
        saved, stats = memory_service.apply_items(db, user, case.get("items") or [])
        loaded = _as_map(memory_service.list_items(db, user, limit=100))
        expect = dict(case.get("expect") or {})
        _add(checks, "only_valid_saved", saved == len(expect), f"saved={saved}")
        _add(checks, "valid_recalled", loaded == expect, "only valid items persisted")
        _add(
            checks,
            "invalid_counted",
            stats.get("invalid", 0) >= int(case.get("expect_invalid_count", 1)),
            f"invalid={stats.get('invalid', 0)}",
        )
        return checks

    if kind == "pii_reject":
        user = str(case["user"])
        saved, stats = memory_service.apply_items(db, user, case.get("items") or [])
        _add(checks, "pii_rejected_count", saved == 0, f"saved={saved}")
        _add(
            checks,
            "pii_stats_recorded",
            stats.get("pii_rejected", 0) == len(case.get("items") or []),
            f"pii_rejected={stats.get('pii_rejected', 0)}",
        )
        rows = _total_rows(db, user)
        _add(checks, "pii_rows_zero", rows == 0, f"rows={rows}")
        _add(checks, "no_raw_pii_in_db", rows == 0, "raw PII values are not persisted")
        return checks

    if kind == "delete_and_clear":
        user_a, user_b = str(case["user_a"]), str(case["user_b"])
        memory_service.apply_items(db, user_a, case.get("items_a") or [])
        memory_service.apply_items(db, user_b, case.get("items_b") or [])
        first_key = str((case.get("items_a") or [{}])[0].get("key"))
        deleted_ok = False
        try:
            res = memory_service.delete_item(db, user_a, first_key)
            deleted_ok = res.get("ok") is True and res.get("deleted") == 1
        except AppError:
            deleted_ok = False
        _add(checks, "delete_own_key", deleted_ok, "owner deleted one own memory")
        missing_rejected = False
        try:
            memory_service.delete_item(db, user_a, "__not_exists__")
        except AppError as exc:
            missing_rejected = exc.status_code == 404 and exc.code == ErrorCode.NOT_FOUND
        _add(checks, "delete_missing_404", missing_rejected, "nonexistent key returns NOT_FOUND")
        cleared = memory_service.clear_items(db, user_a)
        _add(checks, "clear_own", cleared.get("deleted") == 1 and memory_service.list_items(db, user_a) == [], "owner cleared remaining memory")
        b_items = _as_map(memory_service.list_items(db, user_b, limit=100))
        _add(checks, "other_user_untouched", b_items == {"品牌": "美的冰箱"}, "user B memories intact")
        return checks

    if kind == "extraction_cap":
        user = str(case["user"])
        cap = int(case.get("max_items_per_extraction", 2))
        with _override_settings(memory_max_items_per_extraction=cap, memory_ttl_days=0):
            saved, stats = memory_service.apply_items(db, user, case.get("items") or [])
            loaded = _as_map(memory_service.list_items(db, user, limit=100))
            expect_keys = list(case.get("expect_keys") or [])
            _add(checks, "saved_capped", saved == cap, f"saved={saved}")
            _add(checks, "keys_truncated_to_first_n", sorted(loaded) == sorted(expect_keys), "only first N keys persisted")
            _add(checks, "truncated_counted", stats.get("truncated", 0) > 0, f"truncated={stats.get('truncated', 0)}")
        return checks

    if kind == "empty_noop":
        user = str(case["user"])
        saved_empty, _ = memory_service.apply_items(db, user, [])
        saved_no_user, _ = memory_service.apply_items(db, "", [{"key": "k", "value": "v", "category": "fact"}])
        _add(checks, "empty_items_noop", saved_empty == 0, "empty items save nothing")
        _add(checks, "empty_user_noop", saved_no_user == 0, "empty user saves nothing")
        _add(checks, "no_rows_written", _total_rows(db, user) == 0, "no rows inserted")
        return checks

    _add(checks, "known_kind", False, f"unknown kind: {kind}")
    return checks


def run_memory_eval(
    cases_path: Path = CASES_PATH,
    *,
    report_path: Path | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """运行全部记忆场景；返回报告 dict（可选写入 report_path）。"""
    data = json.loads(cases_path.read_text(encoding="utf-8"))
    cases = list(data.get("cases") or [])
    ts = now or memory_service.utcnow_naive()
    results: list[dict[str, Any]] = []
    with tempfile.TemporaryDirectory(prefix="ad_memory_eval_") as tmp:
        engine = create_engine(f"sqlite:///{(Path(tmp) / 'memory_eval.db').as_posix()}")
        try:
            Base.metadata.create_all(engine)
            SessionLocal = sessionmaker(bind=engine, autoflush=False)
            for case in cases:
                db = SessionLocal()
                try:
                    checks = _run_case(case, db, ts)
                finally:
                    db.close()
                results.append(
                    {
                        "id": case.get("id"),
                        "category": case.get("category"),
                        "description": case.get("description", ""),
                        "ok": all(c["ok"] for c in checks),
                        "checks": checks,
                    }
                )
        finally:
            engine.dispose()

    all_checks = [c for r in results for c in r["checks"]]
    total_checks = len(all_checks)
    passed_checks = sum(1 for c in all_checks if c["ok"])

    def _category_checks(category: str) -> list[dict[str, Any]]:
        return [c for r in results if r["category"] == category for c in r["checks"]]

    isolation_checks = _category_checks("isolation")
    cleanup_checks = _category_checks("cleanup")
    privacy_checks = _category_checks("privacy")
    lifecycle_checks = _category_checks("lifecycle")

    def _failed_ratio(checks: list[dict[str, Any]]) -> float:
        if not checks:
            return 0.0
        return round(sum(1 for c in checks if not c["ok"]) / len(checks), 4)

    def _pass_ratio(checks: list[dict[str, Any]]) -> float:
        if not checks:
            return 0.0
        return round(sum(1 for c in checks if c["ok"]) / len(checks), 4)

    summary = {
        "cases_total": len(results),
        "cases_passed": sum(1 for r in results if r["ok"]),
        "scenario_pass_rate": round(
            (sum(1 for r in results if r["ok"]) / len(results)) if results else 0.0, 4
        ),
        "checks_total": total_checks,
        "checks_passed": passed_checks,
        "memory_accuracy": round((passed_checks / total_checks) if total_checks else 0.0, 4),
        "cross_user_bleed_rate": _failed_ratio(isolation_checks),
        "stale_cleanup_rate": _pass_ratio(cleanup_checks),
        "pii_persistence_rate": _failed_ratio(privacy_checks),
        "eviction_pass_rate": _pass_ratio(lifecycle_checks),
    }
    report = {
        "schema_version": "p1-b05-memory-eval",
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "dataset": data.get("name", ""),
        "dataset_version": data.get("version", ""),
        "metrics_note": (
            "memory_accuracy=全部断言通过率；cross_user_bleed_rate/pii_persistence_rate=对应类别断言失败率（应为 0）；"
            "stale_cleanup_rate/eviction_pass_rate=对应类别断言通过率。临时 SQLite 实际执行 service/repository。"
        ),
        "summary": summary,
        "cases": results,
    }
    if report_path is not None:
        report_path.parent.mkdir(parents=True, exist_ok=True)
        report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    return report


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser(description="长期记忆离线评测（P1-B05）")
    ap.add_argument("--offline", action="store_true", help="使用临时 SQLite 离线运行（默认即离线）")
    ap.add_argument("--cases", type=Path, default=CASES_PATH, help="评测场景 JSON 路径")
    ap.add_argument("--report", type=Path, default=DEFAULT_REPORT_PATH, help="报告输出 JSON 路径")
    args = ap.parse_args(argv)
    report = run_memory_eval(args.cases, report_path=args.report)
    print(json.dumps(report["summary"], ensure_ascii=False, indent=2))
    print(f"报告已写入：{args.report}")
    return 0 if report["summary"]["cases_passed"] == report["summary"]["cases_total"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
