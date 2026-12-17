"""维修历史 CRUD 路由（按登录用户隔离）。"""
from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session

from ...core.security import CurrentUser, get_current_user
from ...schemas.common import DeleteResponse
from ...schemas.history import HistoryCreate, HistoryOut
from ...services import history as history_service
from ..deps import get_db

router = APIRouter(tags=["history"])


@router.get("/api/history", response_model=list[HistoryOut])
def list_history(
    limit: int | None = Query(default=None, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
    current_user: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> list[dict]:
    return history_service.list_items(db, current_user.user_id, limit=limit, offset=offset)


@router.post("/api/history", response_model=HistoryOut)
def create_history(
    payload: HistoryCreate,
    current_user: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict:
    return history_service.create_item(db, payload, current_user.user_id)


@router.delete("/api/history/{hid}", response_model=DeleteResponse)
def delete_history(
    hid: int,
    current_user: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict:
    return history_service.delete_item(db, hid, current_user.user_id)
