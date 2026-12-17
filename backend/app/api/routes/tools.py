"""工具类接口路由。"""
from fastapi import APIRouter, Query

from ...schemas.ops import FaultCodeResponse
from ...services import ops as ops_service

router = APIRouter(tags=["tools"])


@router.get(
    "/api/tools/fault-code",
    response_model=FaultCodeResponse,
    response_model_exclude_unset=True,
)
def fault_code(
    brand: str = Query(..., min_length=1, max_length=100),
    category: str = Query(..., min_length=1, max_length=64),
    code: str = Query(..., min_length=1, max_length=64),
    load_type: str | None = Query(default=None, max_length=32),
) -> dict:
    return ops_service.lookup_fault_code_result(brand, category, code, load_type)
