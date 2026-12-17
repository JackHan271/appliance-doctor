"""长期记忆查看与清理路由（user_id 一律由 token 派生，不信任客户端传入）。"""
from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session

from ...core.security import CurrentUser, get_current_user
from ...schemas.memory import ClearMemoryResponse, DeleteMemoryResponse, MemoryItem
from ...services import memory as memory_service
from ..deps import get_db

router = APIRouter(tags=["memory"])


@router.get("/api/memory", response_model=list[MemoryItem])
def list_memory(
    limit: int = Query(default=20, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    current_user: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> list[dict]:
    """查看当前登录用户的长期记忆（跨会话保留的偏好 / 事实 / 结论，默认过滤过期项）。"""
    return memory_service.list_items(
        db, current_user.user_id, limit=limit, offset=offset
    )


@router.delete("/api/memory", response_model=ClearMemoryResponse, response_model_exclude_unset=True)
def clear_memory(
    current_user: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict:
    """清空当前登录用户的长期记忆。"""
    return memory_service.clear_items(db, current_user.user_id)


@router.delete(
    "/api/memory/{key}",
    response_model=DeleteMemoryResponse,
    response_model_exclude_unset=True,
)
def delete_memory(
    key: str,
    current_user: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict:
    """按 key 删除当前用户的一条长期记忆（只能删自己的；不存在/非本人 404）。"""
    return memory_service.delete_item(db, current_user.user_id, key)
