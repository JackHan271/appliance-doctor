"""个人家电名单业务编排（按 user_id 隔离）。"""
from __future__ import annotations

import json

from sqlalchemy.orm import Session

from ..config import settings
from ..core.errors import AppError, ErrorCode
from ..repositories import appliances as repo
from ..schemas.appliance import ApplianceCreate


def list_models(brand: str) -> dict:
    """按品牌读取可选型号（data/models/seed_models.json）。

    数据只作型号输入提示，不要求型号必须命中目录；文件缺失或格式异常时
    返回空列表，不影响手动输入。
    """
    name = (brand or "").strip()
    result: dict = {"brand": name, "models": [], "prefixes": []}
    if not name:
        return result
    path = settings.data_dir / "models" / "seed_models.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return result
    entry = (data.get("brands") or {}).get(name) if isinstance(data, dict) else None
    if not isinstance(entry, dict):
        return result
    # 目前产品只支持冰箱；兼容 seed_models 里存在其他品类或旧结构的情况。
    categories = []
    if isinstance(entry.get("refrigerator"), dict):
        categories.append(entry["refrigerator"])
    else:
        categories.extend(v for v in entry.values() if isinstance(v, dict))
    models: list[str] = []
    prefixes: list[str] = []
    for cat in categories:
        for item in cat.get("examples") or []:
            text = str(item).strip()
            if text and text not in models:
                models.append(text)
        for item in cat.get("prefixes") or []:
            text = str(item).strip()
            if text and text not in prefixes:
                prefixes.append(text)
    result["models"] = models
    result["prefixes"] = prefixes
    return result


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
