# -*- coding: utf-8 -*-
"""请求级上下文：为每个 HTTP 请求生成/透传 request_id，写入响应头并记录访问日志。

用纯 ASGI 中间件实现，避免 BaseHTTPMiddleware 带来的上下文与流式响应开销；
request_id 同时写入 contextvar（日志/服务层可取）与 scope["state"]（异常处理器可取）。
P0-B10：请求结束时写一条 `app.request` INFO 日志（方法/路径/状态码/耗时），
由 `core.logging.JsonFormatter` 自动补 request_id / trace_id / otel_trace_id。
"""
from __future__ import annotations

import logging
import time
from contextvars import ContextVar
from uuid import uuid4

from starlette.types import ASGIApp, Message, Receive, Scope, Send

_HEADER_NAME = "x-request-id"
_MAX_REQUEST_ID_LEN = 128

_request_id: ContextVar[str | None] = ContextVar("request_id", default=None)
_request_logger = logging.getLogger("app.request")


def get_request_id() -> str | None:
    """返回当前请求上下文里的 request_id（非请求上下文返回 None）。"""
    return _request_id.get()


def new_request_id() -> str:
    return uuid4().hex


class RequestIDMiddleware:
    """读取客户端 X-Request-ID（截断防止日志注入），没有则生成；响应头回写。"""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        raw = ""
        for key, value in scope.get("headers") or []:
            if key.lower() == _HEADER_NAME.encode("ascii"):
                raw = value.decode("latin-1").strip()
                break
        request_id = raw[:_MAX_REQUEST_ID_LEN] if raw else new_request_id()

        state = scope.setdefault("state", {})
        state["request_id"] = request_id
        token = _request_id.set(request_id)
        started = time.perf_counter()
        status_code = 500

        async def send_with_request_id(message: Message) -> None:
            nonlocal status_code
            if message["type"] == "http.response.start":
                try:
                    status_code = int(message.get("status", 500))
                except (TypeError, ValueError):
                    status_code = 500
                headers = [
                    (k, v)
                    for k, v in (message.get("headers") or [])
                    if k.lower() != _HEADER_NAME.encode("ascii")
                ]
                headers.append((_HEADER_NAME.encode("ascii"), request_id.encode("latin-1")))
                message = {**message, "headers": headers}
            await send(message)

        try:
            await self.app(scope, receive, send_with_request_id)
        finally:
            duration_ms = round((time.perf_counter() - started) * 1000, 1)
            # 只记录路径（不含 query/body），不记录用户输入或密钥
            _request_logger.info(
                "request.completed",
                extra={
                    "method": scope.get("method", ""),
                    "path": scope.get("path", ""),
                    "status_code": status_code,
                    "duration_ms": duration_ms,
                },
            )
            _request_id.reset(token)
