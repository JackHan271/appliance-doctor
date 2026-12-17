"""诊断相关路由：同步诊断、SSE 流式诊断、异步提交、任务轮询（均需登录，user_id 由 token 派生）。"""
from collections.abc import AsyncIterator

from fastapi import APIRouter, Depends, Header
from fastapi.responses import StreamingResponse

from ...config import settings
from ...core.errors import AppError, ErrorCode
from ...core.security import CurrentUser, get_current_user
from ...media.images import sanitize_image_payload
from ...runtime.store import (
    acquire_idempotency,
    complete_idempotency,
    enforce_rate_limit,
    release_idempotency,
    run_idempotent_sync,
)
from ...schemas.diagnose import (
    DiagnoseRequest,
    DiagnoseResponse,
    JobStatusResponse,
    JobSubmittedResponse,
)
from ...services import jobs as jobs_service
from ...services.diagnosis import run_diagnosis
from ...services.streaming import encode_sse, heartbeat_frame, stream_diagnosis_events

router = APIRouter(tags=["diagnose"])

_IDEMPOTENCY_KEY_MAX_LEN = 128


def _normalize_idempotency_key(key: str | None) -> str | None:
    if key is None:
        return None
    normalized = key.strip()
    if not normalized:
        return None
    if len(normalized) > _IDEMPOTENCY_KEY_MAX_LEN:
        raise AppError(
            f"Idempotency-Key 长度不能超过 {_IDEMPOTENCY_KEY_MAX_LEN}",
            status_code=400,
            code=ErrorCode.BAD_REQUEST,
        )
    return normalized


def _prepare_payload(payload: DiagnoseRequest, user_id: str, scope: str) -> dict:
    """派生 user_id；若携带图片则按用户计图片配额并做服务端校验/净化（P1-B09）。"""
    data = payload.model_dump(exclude_none=True)
    # 不信任请求体里的 user_id：始终使用 JWT 派生身份，打通长期记忆
    data["user_id"] = user_id
    if data.get("image_base64"):
        enforce_rate_limit(
            f"image:{scope}",
            user_id,
            limit=settings.image_rate_limit_per_minute,
            window_seconds=60,
        )
        data = sanitize_image_payload(data)
    return data


@router.post(
    "/api/diagnose",
    response_model=DiagnoseResponse,
    response_model_exclude_unset=True,
)
def diagnose(
    payload: DiagnoseRequest,
    current_user: CurrentUser = Depends(get_current_user),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
) -> dict:
    """多轮诊断入口（同步返回）。首次提供 brand + symptom/图片；回答提供 thread_id + answer。

    支持 `Idempotency-Key`：相同用户+key 的重复请求复用已完成结果，处理中返回 409。
    """
    enforce_rate_limit("POST /api/diagnose", current_user.user_id)
    data = _prepare_payload(payload, current_user.user_id, "POST /api/diagnose")
    key = _normalize_idempotency_key(idempotency_key)
    if key is not None:
        return run_idempotent_sync(
            current_user.user_id,
            key,
            lambda: run_diagnosis(data),
        )
    return run_diagnosis(data)


@router.post("/api/diagnose/stream")
async def diagnose_stream(
    payload: DiagnoseRequest,
    current_user: CurrentUser = Depends(get_current_user),
) -> StreamingResponse:
    """SSE 流式诊断：事件流输出节点/工具/检索/安全/token/终态。

    入参兼容 `/api/diagnose`（首轮或 `thread_id + answer` 多轮恢复）；
    鉴权/限流/校验失败发生在流建立前，仍返回统一 JSON 错误体；
    流内异常由 `error` 事件结构化收尾，客户端断开时清理运行上下文。
    """
    enforce_rate_limit("POST /api/diagnose/stream", current_user.user_id)
    data = _prepare_payload(payload, current_user.user_id, "POST /api/diagnose/stream")

    async def event_generator() -> AsyncIterator[str]:
        event_id = 0
        async for event_type, event_data in stream_diagnosis_events(data):
            if event_type == "heartbeat":
                yield heartbeat_frame()
                continue
            event_id += 1
            yield encode_sse(event_type, event_data, event_id)

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@router.post("/api/diagnose/submit", response_model=JobSubmittedResponse)
async def diagnose_submit(
    payload: DiagnoseRequest,
    current_user: CurrentUser = Depends(get_current_user),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
) -> dict:
    """提交后台诊断任务，立即返回 job_id；支持 `Idempotency-Key` 复用同一提交。"""
    enforce_rate_limit("POST /api/diagnose/submit", current_user.user_id)
    data = _prepare_payload(payload, current_user.user_id, "POST /api/diagnose/submit")
    key = _normalize_idempotency_key(idempotency_key)
    if key is not None:
        state, cached = acquire_idempotency(current_user.user_id, key)
        if state == "completed":
            return cached
        try:
            submitted = await jobs_service.submit_job(data, current_user.user_id)
        except BaseException:
            release_idempotency(current_user.user_id, key)
            raise
        complete_idempotency(current_user.user_id, key, submitted)
        return submitted
    return await jobs_service.submit_job(data, current_user.user_id)


@router.get(
    "/api/diagnose/job/{job_id}",
    response_model=JobStatusResponse,
    response_model_exclude_unset=True,
)
def diagnose_job(
    job_id: str,
    current_user: CurrentUser = Depends(get_current_user),
) -> dict:
    """查询后台诊断任务的状态与结果（仅任务提交者可查）。"""
    return jobs_service.get_job(job_id, current_user.user_id)


@router.post(
    "/api/diagnose/job/{job_id}/cancel",
    response_model=JobStatusResponse,
    response_model_exclude_unset=True,
)
def diagnose_job_cancel(
    job_id: str,
    current_user: CurrentUser = Depends(get_current_user),
) -> dict:
    """取消后台诊断任务（仅任务提交者；running 任务为协作取消）。"""
    return jobs_service.cancel_job(job_id, current_user.user_id)
