"""长期记忆业务编排：规范化/去重/PII 过滤、upsert、TTL 清理与最大条数淘汰。"""
from __future__ import annotations

from collections.abc import Iterable, Mapping
from datetime import datetime, timedelta, timezone
from typing import Any

from pydantic import ValidationError
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ..config import settings
from ..core.errors import AppError, ErrorCode
from ..repositories import memory as repo
from ..safety.guard import redact_pii
from ..safety.schemas import MemoryItem

_ALLOWED_CATEGORIES = {"preference", "fact", "conclusion"}


def utcnow_naive() -> datetime:
    """数据库列是 naïve DateTime；SQLite CURRENT_TIMESTAMP/PostgreSQL now() 均按 UTC 写入。"""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def ttl_cutoff(now: datetime | None = None, ttl_days: int | None = None) -> datetime | None:
    """返回过期截止时间；ttl<=0 表示不启用 TTL。"""
    days = settings.memory_ttl_days if ttl_days is None else ttl_days
    if int(days) <= 0:
        return None
    return (now or utcnow_naive()) - timedelta(days=int(days))


def normalize_key(key: Any) -> str:
    if not isinstance(key, str):
        return ""
    return " ".join(key.split())


def normalize_value(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    return value.strip()


def normalize_category(category: Any) -> str:
    if not isinstance(category, str):
        return "fact"
    cat = category.strip().lower()
    return cat if cat in _ALLOWED_CATEGORIES else "fact"


def sanitize_items(
    items: Iterable[Any], *, max_items: int | None = None
) -> tuple[list[MemoryItem], dict[str, int]]:
    """校验/规范化/去重/拒收 PII 项。

    - 批内同 key 后者覆盖前者（保留首次出现位置）；
    - key/value 含手机号/邮箱/身份证/银行卡等 PII 的整条拒收（不落库）；
    - 非法项（非对象/空值/超长/非法类型）过滤；
    - 最多保留 max_items 条（默认 settings.memory_max_items_per_extraction）。
    """
    stats = {"invalid": 0, "pii_rejected": 0, "duplicates": 0, "truncated": 0}
    limit = settings.memory_max_items_per_extraction if max_items is None else max_items
    limit = max(0, int(limit))
    deduped: dict[str, MemoryItem] = {}
    for raw in items or []:
        if isinstance(raw, Mapping):
            key = normalize_key(raw.get("key"))
            value = normalize_value(raw.get("value"))
            category = normalize_category(raw.get("category"))
        elif isinstance(raw, MemoryItem):
            key = normalize_key(raw.key)
            value = normalize_value(raw.value)
            category = normalize_category(raw.category)
        else:
            stats["invalid"] += 1
            continue
        if not key or not value:
            stats["invalid"] += 1
            continue
        # 原始 PII 一律拒收（不存入占位符记忆，避免噪音与隐私残留）
        key_pii = redact_pii(key)
        value_pii = redact_pii(value)
        if key_pii.hit_types or value_pii.hit_types:
            stats["pii_rejected"] += 1
            continue
        try:
            item = MemoryItem.model_validate(
                {"key": key, "value": value, "category": category}
            )
        except ValidationError:
            stats["invalid"] += 1
            continue
        if item.key in deduped:
            stats["duplicates"] += 1
        deduped[item.key] = item  # 后者覆盖前者
    result = list(deduped.values())
    if limit and len(result) > limit:
        stats["truncated"] = len(result) - limit
        result = result[:limit]
    elif limit == 0:
        stats["truncated"] = len(result)
        result = []
    return result, stats


def _update_row(row: Any, item: MemoryItem, now: datetime) -> None:
    """更新 ORM 行字段（SQLAlchemy 声明式属性在 mypy 下为 Column 类型，用 setattr 规避）。"""
    setattr(row, "value", item.value)
    setattr(row, "category", item.category)
    setattr(row, "updated_at", now)


def _upsert_one(
    db: Session, user_id: str, item: MemoryItem, now: datetime
) -> None:
    """单条 upsert；唯一约束并发冲突时回滚并重试一次更新已有行。"""
    try:
        row = repo.get_memory(db, user_id, item.key)
        if row is not None:
            _update_row(row, item, now)
        else:
            repo.add_memory(
                db,
                user_id,
                item.key,
                item.value,
                item.category,
                updated_at=now,
            )
        db.commit()
    except IntegrityError:
        db.rollback()
        row = repo.get_memory(db, user_id, item.key)
        if row is None:
            raise
        _update_row(row, item, now)
        db.commit()


def _enforce_max_items(db: Session, user_id: str, max_items: int) -> int:
    if max_items <= 0:
        return 0
    rows = repo.list_all_memories(db, user_id)
    if len(rows) <= max_items:
        return 0
    removed = 0
    for row in rows[max_items:]:
        db.delete(row)
        removed += 1
    db.commit()
    return removed


def list_items(
    db: Session, user_id: str, *, limit: int = 20, offset: int = 0
) -> list[dict]:
    cutoff = ttl_cutoff()
    return [
        item.to_dict()
        for item in repo.list_memories(
            db, user_id, limit=limit, offset=offset, cutoff=cutoff
        )
    ]


def apply_items(
    db: Session,
    user_id: str,
    items: Iterable[Any],
    *,
    now: datetime | None = None,
    max_items_per_extraction: int | None = None,
    max_per_user: int | None = None,
) -> tuple[int, dict[str, int]]:
    """把记忆项规范化后写入；返回 (写入条数, 过滤统计)。"""
    if not user_id or not items:
        return 0, {"invalid": 0, "pii_rejected": 0, "duplicates": 0, "truncated": 0}
    ts = now or utcnow_naive()
    clean_items, stats = sanitize_items(
        items, max_items=max_items_per_extraction
    )
    if not clean_items:
        return 0, stats

    # 写入前顺手清理该用户的过期记忆，避免过期项参与条数上限
    cutoff = ttl_cutoff(now=ts)
    if cutoff is not None:
        try:
            repo.delete_expired(db, cutoff, user_id=user_id)
            db.commit()
        except Exception:  # noqa: BLE001 - 清理失败不阻断写入
            db.rollback()

    saved = 0
    for item in clean_items:
        _upsert_one(db, user_id, item, ts)
        saved += 1

    limit = settings.memory_max_per_user if max_per_user is None else max_per_user
    _enforce_max_items(db, user_id, int(limit))
    return saved, stats


def delete_item(db: Session, user_id: str, key: str) -> dict:
    normalized = normalize_key(key)
    if not normalized:
        raise AppError("记忆不存在", status_code=404, code=ErrorCode.NOT_FOUND)
    try:
        deleted = repo.delete_memory(db, user_id, normalized)
        db.commit()
    except Exception:
        db.rollback()
        raise
    if deleted <= 0:
        raise AppError("记忆不存在", status_code=404, code=ErrorCode.NOT_FOUND)
    return {"ok": True, "deleted": deleted, "key": normalized}


def clear_items(db: Session, user_id: str) -> dict:
    try:
        deleted = repo.delete_memories(db, user_id)
        db.commit()
    except Exception:
        db.rollback()
        raise
    return {"ok": True, "deleted": deleted}


def cleanup_expired(
    db: Session, *, user_id: str | None = None, now: datetime | None = None
) -> int:
    cutoff = ttl_cutoff(now=now)
    if cutoff is None:
        return 0
    try:
        deleted = repo.delete_expired(db, cutoff, user_id=user_id)
        db.commit()
    except Exception:
        db.rollback()
        raise
    return deleted
