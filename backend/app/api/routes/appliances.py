"""个人家电名单 CRUD 路由（按登录用户隔离）。"""
from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session

from ...core.security import CurrentUser, get_current_user
from ...schemas.appliance import ApplianceCreate, ApplianceOut, ModelCatalogOut
from ...schemas.common import DeleteResponse
from ...services import appliances as appliance_service
from ..deps import get_db

router = APIRouter(tags=["appliances"])


@router.get("/api/models", response_model=ModelCatalogOut)
def list_models(brand: str = Query(..., min_length=1, max_length=100)) -> dict:
    """按品牌拉取可选型号（公开目录；前端选品牌后调用，仍支持手动输入）。"""
    return appliance_service.list_models(brand)


@router.get("/api/appliances", response_model=list[ApplianceOut])
def list_appliances(
    limit: int | None = Query(default=None, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
    current_user: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> list[dict]:
    return appliance_service.list_items(db, current_user.user_id, limit=limit, offset=offset)


@router.post("/api/appliances", response_model=ApplianceOut)
def create_appliance(
    payload: ApplianceCreate,
    current_user: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict:
    return appliance_service.create_item(db, payload, current_user.user_id)


@router.delete("/api/appliances/{aid}", response_model=DeleteResponse)
def delete_appliance(
    aid: int,
    current_user: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict:
    return appliance_service.delete_item(db, aid, current_user.user_id)
