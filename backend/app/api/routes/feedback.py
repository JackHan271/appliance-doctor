"""产品反馈、人工售后与 bad case 审核路由（P1-B07）。

用户端（guest JWT，按 user_id 隔离）：
  POST /api/feedback, GET /api/feedback/mine
  POST /api/escalations, GET /api/escalations/mine

管理端（X-Admin-Key / require_admin，fail-closed）：
  GET  /api/admin/bad-cases
  POST /api/admin/bad-cases/{bad_case_id}/review
  GET  /api/admin/escalations
  POST /api/admin/escalations/{escalation_id}/status
  GET  /api/admin/business-metrics
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session

from ...core.security import CurrentUser, get_current_user, require_admin
from ...schemas.feedback import (
    BadCaseListResponse,
    BadCaseReviewRequest,
    BadCaseReviewResponse,
    BusinessMetricsResponse,
    EscalationCreate,
    EscalationListResponse,
    EscalationOut,
    EscalationReceipt,
    EscalationStatusUpdate,
    FeedbackCreate,
    FeedbackItem,
    FeedbackReceipt,
)
from ...services import feedback as feedback_service
from ..deps import get_db

router = APIRouter(tags=["feedback"])
admin_router = APIRouter(tags=["admin"], dependencies=[Depends(require_admin)])


@router.post("/api/feedback", response_model=FeedbackReceipt)
def submit_feedback(
    payload: FeedbackCreate,
    current_user: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict:
    """提交「已解决 / 未解决」反馈；unresolved 自动进入 bad case 待审池（pending）。"""
    return feedback_service.submit_feedback(db, current_user.user_id, payload)


@router.get("/api/feedback/mine", response_model=list[FeedbackItem])
def list_my_feedback(
    limit: int = Query(default=20, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    current_user: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> list[dict]:
    return feedback_service.list_my_feedback(
        db, current_user.user_id, limit=limit, offset=offset
    )


@router.post("/api/escalations", response_model=EscalationReceipt)
def create_escalation(
    payload: EscalationCreate,
    current_user: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict:
    """申请转人工售后（高风险/证据不足时前端突出引导；普通用户也可主动申请）。"""
    return feedback_service.create_escalation(db, current_user.user_id, payload)


@router.get("/api/escalations/mine", response_model=list[EscalationOut])
def list_my_escalations(
    limit: int = Query(default=20, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    current_user: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> list[dict]:
    return feedback_service.list_my_escalations(
        db, current_user.user_id, limit=limit, offset=offset
    )


# ---------------------------------------------------------------- admin


@admin_router.get("/api/admin/bad-cases", response_model=BadCaseListResponse)
def admin_list_bad_cases(
    status: str | None = Query(default=None, description="pending / approved / rejected / all"),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    db: Session = Depends(get_db),
) -> dict:
    return feedback_service.list_bad_cases_admin(
        db, status=status, limit=limit, offset=offset
    )


@admin_router.post(
    "/api/admin/bad-cases/{bad_case_id}/review",
    response_model=BadCaseReviewResponse,
)
def admin_review_bad_case(
    bad_case_id: int,
    payload: BadCaseReviewRequest,
    db: Session = Depends(get_db),
) -> dict:
    """审核 bad case：approve 需补全评估标签并导出到独立文件；reject 不导出。"""
    return feedback_service.review_bad_case(db, bad_case_id, payload)


@admin_router.get("/api/admin/escalations", response_model=EscalationListResponse)
def admin_list_escalations(
    status: str | None = Query(default=None, description="pending_manual / in_progress / closed / all"),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    db: Session = Depends(get_db),
) -> dict:
    return feedback_service.list_escalations_admin(
        db, status=status, limit=limit, offset=offset
    )


@admin_router.post(
    "/api/admin/escalations/{escalation_id}/status",
    response_model=EscalationOut,
)
def admin_update_escalation_status(
    escalation_id: int,
    payload: EscalationStatusUpdate,
    db: Session = Depends(get_db),
) -> dict:
    return feedback_service.update_escalation_status(db, escalation_id, payload)


@admin_router.get("/api/admin/business-metrics", response_model=BusinessMetricsResponse)
def admin_business_metrics(db: Session = Depends(get_db)) -> dict:
    """业务指标（self-repair 解决率 / 转人工率 / 升级准确率 / bad case 审核情况）。"""
    return feedback_service.business_metrics(db)
