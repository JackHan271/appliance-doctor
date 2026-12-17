"""管理运维路由（要求 X-Admin-Key 与 ADMIN_API_KEY 一致，fail-closed）。"""
from fastapi import APIRouter, Depends

from ...core.security import require_admin
from ...schemas.ops import (
    IndexActionResponse,
    IndexStatusResponse,
    IndexSwitchRequest,
    ReindexResponse,
)
from ...services import ops as ops_service

router = APIRouter(tags=["admin"])


@router.post(
    "/api/admin/reindex",
    response_model=ReindexResponse,
    dependencies=[Depends(require_admin)],
)
def reindex() -> dict:
    """安全刷新 active 索引指针、BM25 与 rag 缓存（不必重启服务，不触碰 checkpoint）。"""
    return ops_service.refresh_indexes()


@router.get(
    "/api/admin/index/status",
    response_model=IndexStatusResponse,
    dependencies=[Depends(require_admin)],
)
def index_status() -> dict:
    """查看索引 active/previous/versions 状态（不读取向量内容）。"""
    return ops_service.get_index_status()


@router.post(
    "/api/admin/index/switch",
    response_model=IndexActionResponse,
    dependencies=[Depends(require_admin)],
)
def index_switch(payload: IndexSwitchRequest) -> dict:
    """把 active 索引切到指定版本；未通过评估默认 409 拒绝，force=true 显式绕过并记录。"""
    return ops_service.switch_index_version(payload.version, force=payload.force)


@router.post(
    "/api/admin/index/rollback",
    response_model=IndexActionResponse,
    dependencies=[Depends(require_admin)],
)
def index_rollback() -> dict:
    """回滚到 previous 索引版本。"""
    return ops_service.rollback_index()
