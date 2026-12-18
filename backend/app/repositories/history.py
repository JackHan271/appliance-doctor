"""维修历史数据访问（按 user_id 隔离）。"""
import json

from sqlalchemy.orm import Session

from ..db import RepairHistory
from ..schemas.history import HistoryCreate

_MAX_CITATIONS = 20


def list_history(
    db: Session, user_id: str, *, limit: int | None = None, offset: int = 0
) -> list[RepairHistory]:
    query = (
        db.query(RepairHistory)
        .filter(RepairHistory.user_id == user_id)
        .order_by(RepairHistory.id.desc())
    )
    if offset:
        query = query.offset(offset)
    if limit is not None:
        query = query.limit(limit)
    return list(query.all())


def add_history(db: Session, payload: HistoryCreate, user_id: str) -> RepairHistory:
    item = RepairHistory(
        user_id=user_id,
        brand=payload.brand,
        model=payload.model,
        level=payload.level,
        issue=payload.issue,
        detail=payload.detail,
        appliance_id=payload.appliance_id,
        citations=json.dumps(payload.citations[:_MAX_CITATIONS], ensure_ascii=False) if payload.citations else "",
    )
    db.add(item)
    return item


def get_history(db: Session, history_id: int, user_id: str) -> RepairHistory | None:
    return (
        db.query(RepairHistory)
        .filter(RepairHistory.id == history_id, RepairHistory.user_id == user_id)
        .first()
    )


def delete_history(db: Session, item: RepairHistory) -> None:
    db.delete(item)
