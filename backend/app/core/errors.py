# -*- coding: utf-8 -*-
"""统一错误体与全局异常处理。

错误响应统一为：
    {"code": "VALIDATION_ERROR", "message": "...", "request_id": "..."}
（校验错误额外带 details）。成功响应保持各自既有结构，不强行包一层 data。
"""
from __future__ import annotations

import logging
from typing import Any

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from sqlalchemy.exc import SQLAlchemyError
from starlette.exceptions import HTTPException as StarletteHTTPException

from .request_context import get_request_id, new_request_id

logger = logging.getLogger("app.errors")


class ErrorCode:
    VALIDATION_ERROR = "VALIDATION_ERROR"
    BAD_REQUEST = "BAD_REQUEST"
    UNAUTHORIZED = "UNAUTHORIZED"
    FORBIDDEN = "FORBIDDEN"
    NOT_FOUND = "NOT_FOUND"
    METHOD_NOT_ALLOWED = "METHOD_NOT_ALLOWED"
    INTERNAL_ERROR = "INTERNAL_ERROR"
    SERVICE_UNAVAILABLE = "SERVICE_UNAVAILABLE"
    RATE_LIMITED = "RATE_LIMITED"
    RUN_TIMEOUT = "RUN_TIMEOUT"
    RUN_CANCELLED = "RUN_CANCELLED"
    RUN_BUDGET_EXCEEDED = "RUN_BUDGET_EXCEEDED"
    LLM_UNAVAILABLE = "LLM_UNAVAILABLE"
    TOOL_UNAVAILABLE = "TOOL_UNAVAILABLE"
    IDEMPOTENCY_IN_PROGRESS = "IDEMPOTENCY_IN_PROGRESS"
    JOB_ALREADY_FINISHED = "JOB_ALREADY_FINISHED"
    BAD_CASE_ALREADY_REVIEWED = "BAD_CASE_ALREADY_REVIEWED"
    IMAGE_TOO_LARGE = "IMAGE_TOO_LARGE"
    UNSUPPORTED_IMAGE_TYPE = "UNSUPPORTED_IMAGE_TYPE"
    INVALID_IMAGE = "INVALID_IMAGE"
    INDEX_VERSION_NOT_FOUND = "INDEX_VERSION_NOT_FOUND"
    INDEX_EVALUATION_REQUIRED = "INDEX_EVALUATION_REQUIRED"
    HTTP_ERROR = "HTTP_ERROR"


_STATUS_TO_CODE = {
    400: ErrorCode.BAD_REQUEST,
    401: ErrorCode.UNAUTHORIZED,
    403: ErrorCode.FORBIDDEN,
    404: ErrorCode.NOT_FOUND,
    405: ErrorCode.METHOD_NOT_ALLOWED,
    413: ErrorCode.IMAGE_TOO_LARGE,
    415: ErrorCode.UNSUPPORTED_IMAGE_TYPE,
    429: ErrorCode.RATE_LIMITED,
    503: ErrorCode.SERVICE_UNAVAILABLE,
}


class AppError(Exception):
    """业务显式抛出的可预期错误。"""

    def __init__(
        self,
        message: str,
        *,
        status_code: int = 400,
        code: str = ErrorCode.BAD_REQUEST,
        details: Any = None,
        headers: dict[str, str] | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code
        self.code = code
        self.details = details
        self.headers = headers


def _resolve_request_id(request: Request) -> str:
    state = getattr(request, "state", None)
    from_state = getattr(state, "request_id", None) if state is not None else None
    return from_state or get_request_id() or new_request_id()


def error_response(
    request: Request,
    *,
    status_code: int,
    code: str,
    message: str,
    details: Any = None,
    headers: dict[str, str] | None = None,
) -> JSONResponse:
    request_id = _resolve_request_id(request)
    content: dict[str, Any] = {"code": code, "message": message, "request_id": request_id}
    if details is not None:
        content["details"] = details
    response_headers = {"X-Request-ID": request_id}
    if headers:
        response_headers.update(headers)
    return JSONResponse(status_code=status_code, content=content, headers=response_headers)


def _validation_details(exc: RequestValidationError) -> list[dict[str, Any]]:
    """只保留可 JSON 序列化的字段，避免把异常对象/输入大字段塞进响应。"""
    details: list[dict[str, Any]] = []
    for err in exc.errors():
        loc = err.get("loc", ())
        details.append(
            {
                "loc": [str(part) for part in loc],
                "msg": str(err.get("msg", "")),
                "type": str(err.get("type", "")),
            }
        )
    return details


def app_error_handler(request: Request, exc: AppError) -> JSONResponse:
    return error_response(
        request,
        status_code=exc.status_code,
        code=exc.code,
        message=exc.message,
        details=exc.details,
        headers=exc.headers,
    )


def validation_exception_handler(request: Request, exc: RequestValidationError) -> JSONResponse:
    return error_response(
        request,
        status_code=422,
        code=ErrorCode.VALIDATION_ERROR,
        message="请求参数校验失败",
        details=_validation_details(exc),
    )


def http_exception_handler(request: Request, exc: StarletteHTTPException) -> JSONResponse:
    code = _STATUS_TO_CODE.get(exc.status_code, ErrorCode.HTTP_ERROR)
    detail = exc.detail
    if isinstance(detail, str):
        message = detail
        details = None
    elif detail is None:
        message = "请求失败"
        details = None
    else:
        message = "请求失败"
        details = detail

    response = error_response(
        request,
        status_code=exc.status_code,
        code=code,
        message=message,
        details=details,
    )
    if exc.headers:
        for key, value in exc.headers.items():
            response.headers[key] = value
    return response


def sqlalchemy_exception_handler(request: Request, exc: SQLAlchemyError) -> JSONResponse:
    """数据库依赖故障（连接失败/超时/操作异常）统一降级为 503，不泄露连接串或堆栈。"""
    request_id = _resolve_request_id(request)
    logger.exception(
        "数据库依赖异常 request_id=%s path=%s error_type=%s",
        request_id,
        request.url.path,
        type(exc).__name__,
    )
    return error_response(
        request,
        status_code=503,
        code=ErrorCode.SERVICE_UNAVAILABLE,
        message="数据库服务暂时不可用，请稍后重试",
    )


def unhandled_exception_handler(request: Request, exc: Exception) -> JSONResponse:
    request_id = _resolve_request_id(request)
    logger.exception("未处理异常 request_id=%s path=%s", request_id, request.url.path)
    return error_response(
        request,
        status_code=500,
        code=ErrorCode.INTERNAL_ERROR,
        message="服务器内部错误",
    )


def register_exception_handlers(app: FastAPI) -> None:
    app.add_exception_handler(AppError, app_error_handler)  # type: ignore[arg-type]
    app.add_exception_handler(RequestValidationError, validation_exception_handler)  # type: ignore[arg-type]
    app.add_exception_handler(SQLAlchemyError, sqlalchemy_exception_handler)  # type: ignore[arg-type]
    app.add_exception_handler(StarletteHTTPException, http_exception_handler)  # type: ignore[arg-type]
    app.add_exception_handler(Exception, unhandled_exception_handler)
