"""个人家电名单数据访问（按 user_id 隔离）。"""
from sqlalchemy.orm import Session

from ..db import Appliance
from ..schemas.appliance import ApplianceCreate


def list_appliances(
    db: Session, user_id: str, *, limit: int | None = None, offset: int = 0
) -> list[Appliance]:
    query = (
        db.query(Appliance)
        .filter(Appliance.user_id == user_id)
        .order_by(Appliance.id)
    )
    if offset:
        query = query.offset(offset)
    if limit is not None:
        query = query.limit(limit)
    return list(query.all())


def add_appliance(db: Session, payload: ApplianceCreate, user_id: str) -> Appliance:
    item = Appliance(
        user_id=user_id,
        brand=payload.brand,
        model=payload.model,
        category=payload.category,
        category_en=payload.category_en,
        purchase_date=payload.date,
        warranty=payload.warranty,
    )
    db.add(item)
    return item


def get_appliance(db: Session, appliance_id: int, user_id: str) -> Appliance | None:
    return (
        db.query(Appliance)
        .filter(Appliance.id == appliance_id, Appliance.user_id == user_id)
        .first()
    )


def delete_appliance(db: Session, item: Appliance) -> None:
    db.delete(item)
