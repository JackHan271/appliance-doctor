# -*- coding: utf-8 -*-
"""Prometheus 指标与 HTTP 请求统计（P0-B10）。

设计要点：
- 指标只记录低基数字段（方法、路由模板/规范化路径、状态码、模型、任务、结果），
  不把原始 URL id、prompt 或用户输入放进 label，避免卡片爆炸与信息泄露；
- 使用 prometheus_client 默认 REGISTRY；指标写入异常全部吞咽，不影响业务。
"""
from __future__ import annotations

import re
import time

from prometheus_client import CONTENT_TYPE_LATEST, Counter, Histogram, generate_latest
from starlette.types import ASGIApp, Message, Receive, Scope, Send

HTTP_REQUESTS = Counter(
    "app_http_requests_total",
    "Total HTTP requests handled by the FastAPI app",
    ["method", "path", "status"],
)
HTTP_DURATION = Histogram(
    "app_http_request_duration_seconds",
    "HTTP request duration in seconds",
    ["method", "path"],
)
LLM_CALLS = Counter(
    "app_llm_calls_total",
    "LLM calls recorded by the observability layer",
    ["model", "task", "cached"],
)
LLM_TOKENS = Counter(
    "app_llm_tokens_total",
    "LLM tokens recorded by the observability layer",
    ["model", "direction"],
)
AGENT_RUNS = Counter(
    "app_agent_runs_total",
    "Diagnosis agent runs by terminal outcome",
    ["status"],
)
SAFETY_BLOCKS = Counter(
    "app_safety_blocks_total",
    "Safety guardrail block / escalation events",
    ["stage", "reason"],
)

_ID_SEGMENT = re.compile(r"/(?:\d+|[0-9a-fA-F]{8,}|[0-9a-fA-F-]{32,})(?=/|$)")


def _normalize_path(raw_path: str) -> str:
    """把数值/UUID/hex id 归并为 {id}，避免默认 label 基数随用户输入增长。"""
    return _ID_SEGMENT.sub("/{id}", raw_path or "/")


def _route_path(scope: Scope) -> str:
    route = scope.get("route")
    if route is not None:
        template = getattr(route, "path", None)
        if isinstance(template, str) and template:
            return template
    return _normalize_path(str(scope.get("path", "/")))


def record_http_request(method: str, path: str, status: int, duration_seconds: float) -> None:
    try:
        HTTP_REQUESTS.labels(method=method, path=path, status=str(status)).inc()
        HTTP_DURATION.labels(method=method, path=path).observe(max(0.0, duration_seconds))
    except Exception:  # noqa: BLE001 - 指标失败不影响业务
        pass


def record_llm_call(model: str, task: str = "unknown", cached: bool = False) -> None:
    try:
        LLM_CALLS.labels(model=model or "unknown", task=task or "unknown", cached=str(bool(cached)).lower()).inc()
    except Exception:  # noqa: BLE001
        pass


def record_llm_tokens(model: str, prompt_tokens: int, completion_tokens: int) -> None:
    try:
        label_model = model or "unknown"
        if prompt_tokens:
            LLM_TOKENS.labels(model=label_model, direction="input").inc(int(prompt_tokens))
        if completion_tokens:
            LLM_TOKENS.labels(model=label_model, direction="output").inc(int(completion_tokens))
    except Exception:  # noqa: BLE001
        pass


def record_agent_run(status: str) -> None:
    try:
        AGENT_RUNS.labels(status=status or "unknown").inc()
    except Exception:  # noqa: BLE001
        pass


def record_safety_event(stage: str, reason: str = "unknown") -> None:
    try:
        SAFETY_BLOCKS.labels(stage=stage or "unknown", reason=reason or "unknown").inc()
    except Exception:  # noqa: BLE001
        pass


def metrics_payload() -> tuple[bytes, str]:
    """返回 Prometheus 文本格式指标体与 Content-Type。"""
    return generate_latest(), CONTENT_TYPE_LATEST


class MetricsMiddleware:
    """纯 ASGI 中间件：统计 HTTP 请求次数与耗时，异常也按 500 记录并原样抛出。"""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        started = time.perf_counter()
        status_code = 500

        async def send_with_status(message: Message) -> None:
            nonlocal status_code
            if message["type"] == "http.response.start":
                try:
                    status_code = int(message.get("status", 500))
                except (TypeError, ValueError):
                    status_code = 500
            await send(message)

        try:
            await self.app(scope, receive, send_with_status)
        finally:
            duration = time.perf_counter() - started
            method = str(scope.get("method", "GET"))
            record_http_request(method, _route_path(scope), status_code, duration)
