"""长期记忆数据访问（按 user_id 隔离，支持 TTL 过滤与清理）。"""
from __future__ import annotations

from datetime import datetime
from typing import Any, cast

from sqlalchemy.orm import Session

from ..db import UserMemory


def list_memories(
    db: Session,
    user_id: str,
    *,
    limit: int = 20,
    offset: int = 0,
    cutoff: datetime | None = None,
) -> list[UserMemory]:
    """按更新时间倒序列出用户记忆；cutoff 非空时过滤掉早于 cutoff 的过期项。"""
    query = db.query(UserMemory).filter(UserMemory.user_id == user_id)
    if cutoff is not None:
        query = query.filter(cast(Any, UserMemory.updated_at >= cutoff))
    query = query.order_by(UserMemory.updated_at.desc(), UserMemory.id.desc())
    if offset:
        query = query.offset(offset)
    return list(query.limit(limit).all())


def list_all_memories(db: Session, user_id: str) -> list[UserMemory]:
    """列出某用户全部记忆（按更新时间/ID 倒序），用于淘汰超限项。"""
    return list(
        db.query(UserMemory)
        .filter(UserMemory.user_id == user_id)
        .order_by(UserMemory.updated_at.desc(), UserMemory.id.desc())
        .all()
    )


def get_memory(db: Session, user_id: str, key: str) -> UserMemory | None:
    return (
        db.query(UserMemory)
        .filter(UserMemory.user_id == user_id, UserMemory.key == key)
        .first()
    )


def add_memory(
    db: Session,
    user_id: str,
    key: str,
    value: str,
    category: str,
    *,
    updated_at: datetime | None = None,
) -> UserMemory:
    item = UserMemory(
        user_id=user_id,
        key=key,
        value=value,
        category=category,
        updated_at=updated_at,
    )
    db.add(item)
    return item


def delete_memory(db: Session, user_id: str, key: str) -> int:
    deleted = (
        db.query(UserMemory)
        .filter(UserMemory.user_id == user_id, UserMemory.key == key)
        .delete(synchronize_session=False)
    )
    return int(deleted or 0)


def delete_memories(db: Session, user_id: str) -> int:
    deleted = (
        db.query(UserMemory)
        .filter(UserMemory.user_id == user_id)
        .delete(synchronize_session=False)
    )
    return int(deleted or 0)


def delete_expired(
    db: Session, cutoff: datetime, *, user_id: str | None = None
) -> int:
    """删除 updated_at 早于 cutoff 的记忆；user_id 为空时清理全部用户。"""
    query = db.query(UserMemory).filter(cast(Any, UserMemory.updated_at < cutoff))
    if user_id is not None:
        query = query.filter(UserMemory.user_id == user_id)
    deleted = query.delete(synchronize_session=False)
    return int(deleted or 0)
