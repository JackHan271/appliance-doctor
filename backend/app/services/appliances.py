"""个人家电名单业务编排（按 user_id 隔离）。"""
from sqlalchemy.orm import Session

from ..core.errors import AppError, ErrorCode
from ..repositories import appliances as repo
from ..schemas.appliance import ApplianceCreate


def list_items(
    db: Session, user_id: str, *, limit: int | None = None, offset: int = 0
) -> list[dict]:
    return [
        item.to_dict()
        for item in repo.list_appliances(db, user_id, limit=limit, offset=offset)
    ]


def create_item(db: Session, payload: ApplianceCreate, user_id: str) -> dict:
    item = repo.add_appliance(db, payload, user_id)
    try:
        db.commit()
    except Exception:
        db.rollback()
        raise
    db.refresh(item)
    return item.to_dict()


def delete_item(db: Session, appliance_id: int, user_id: str) -> dict:
    item = repo.get_appliance(db, appliance_id, user_id)
    if item is None:
        raise AppError("家电不存在", status_code=404, code=ErrorCode.NOT_FOUND)
    try:
        repo.delete_appliance(db, item)
        db.commit()
    except Exception:
        db.rollback()
        raise
    return {"ok": True}
