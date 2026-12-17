"""维修历史业务编排（按 user_id 隔离）。"""
from sqlalchemy.orm import Session

from ..core.errors import AppError, ErrorCode
from ..repositories import appliances as appliance_repo
from ..repositories import history as repo
from ..schemas.history import HistoryCreate


def list_items(
    db: Session, user_id: str, *, limit: int | None = None, offset: int = 0
) -> list[dict]:
    return [
        item.to_dict()
        for item in repo.list_history(db, user_id, limit=limit, offset=offset)
    ]


def create_item(db: Session, payload: HistoryCreate, user_id: str) -> dict:
    if payload.appliance_id is not None:
        appliance = appliance_repo.get_appliance(db, payload.appliance_id, user_id)
        if appliance is None:
            raise AppError("关联的家电不存在", status_code=404, code=ErrorCode.NOT_FOUND)
    item = repo.add_history(db, payload, user_id)
    try:
        db.commit()
    except Exception:
        db.rollback()
        raise
    db.refresh(item)
    return item.to_dict()


def delete_item(db: Session, history_id: int, user_id: str) -> dict:
    item = repo.get_history(db, history_id, user_id)
    if item is None:
        raise AppError("维修记录不存在", status_code=404, code=ErrorCode.NOT_FOUND)
    try:
        repo.delete_history(db, item)
        db.commit()
    except Exception:
        db.rollback()
        raise
    return {"ok": True}
