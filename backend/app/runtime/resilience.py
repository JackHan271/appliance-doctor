# -*- coding: utf-8 -*-
"""LLM 调用韧性：超时/有限重试/熔断/跨 provider fallback（P1-B01）。

边界：
- 只对只读、幂等的 LLM 推理重试（timeout / connection / 429 / 5xx 等瞬态错误）；
- 非瞬态错误（配置错误、参数错误、业务异常）不重试；
- 每个 provider 独立熔断器（pybreaker），打开后直接跳过该 provider；
- primary 失败/熔断后尝试配置的 fallback provider；全部失败抛统一
  `LLM_UNAVAILABLE`（503），不泄露密钥或堆栈；
- 离线 mock/replay 路径在 llm.py 中提前返回，不经过本模块的联网逻辑。
"""
from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Any, TypeVar

import httpx
from pybreaker import CircuitBreaker, CircuitBreakerError
from tenacity import Retrying, retry_if_exception, stop_after_attempt, wait_exponential

from ..config import settings
from ..core.errors import AppError, ErrorCode
from .context import current_run_context

logger = logging.getLogger("app.runtime.resilience")

T = TypeVar("T")

_TRANSIENT_STATUS = {408, 425, 429, 500, 502, 503, 504}
_breakers: dict[tuple[str, int, float], CircuitBreaker] = {}


def reset_circuit_breakers() -> None:
    """清空熔断器（测试/配置热更新用）。"""
    _breakers.clear()


def _status_code(exc: BaseException) -> int | None:
    value: Any = getattr(exc, "status_code", None)
    if isinstance(value, int):
        return value
    response: Any = getattr(exc, "response", None)
    value = getattr(response, "status_code", None)
    if isinstance(value, int):
        return value
    return None


def is_transient_error(exc: BaseException) -> bool:
    """判断异常是否属于可重试的瞬态外部错误。"""
    if isinstance(exc, (TimeoutError, ConnectionError, httpx.TimeoutException, httpx.TransportError)):
        return True
    if isinstance(exc, CircuitBreakerError):
        return False
    if isinstance(exc, AppError):
        return False
    status = _status_code(exc)
    if status in _TRANSIENT_STATUS:
        return True
    name = type(exc).__name__.lower()
    transient_markers = (
        "timeout",
        "ratelimit",
        "toomanyrequests",
        "apiconnection",
        "internalserver",
        "serviceunavailable",
        "overloaded",
    )
    return any(marker in name for marker in transient_markers)


def _get_breaker(provider: str) -> CircuitBreaker:
    fail_max = max(1, int(settings.llm_circuit_fail_max))
    reset_timeout = max(1, int(settings.llm_circuit_reset_seconds))
    key = (provider, fail_max, reset_timeout)
    breaker = _breakers.get(key)
    if breaker is None:
        breaker = CircuitBreaker(
            fail_max=fail_max,
            reset_timeout=reset_timeout,
            name=f"llm-{provider}-{fail_max}-{reset_timeout}",
        )
        _breakers[key] = breaker
    return breaker


def _before_sleep(_retry_state: Any) -> None:
    ctx = current_run_context()
    if ctx is not None:
        ctx.record_retry()


def _call_provider(provider: str, fn: Callable[[], T]) -> T:
    """单个 provider：重试（tenacity）+ 熔断（pybreaker）。"""
    breaker = _get_breaker(provider)
    ctx = current_run_context()
    max_attempts = max(1, int(settings.llm_max_retries) + 1)
    wait_seconds = max(0.0, float(settings.llm_retry_wait_seconds))
    retrying = Retrying(
        stop=stop_after_attempt(max_attempts),
        wait=wait_exponential(multiplier=wait_seconds, max=wait_seconds * 8 if wait_seconds else 0),
        retry=retry_if_exception(is_transient_error),
        reraise=True,
        before_sleep=_before_sleep,
    )

    def _attempt() -> T:
        if ctx is not None:
            ctx.check_ready()
        return breaker.call(fn)

    return retrying(_attempt)


def call_with_fallback(
    primary_provider: str,
    primary_call: Callable[[], T],
    *,
    fallback_provider: str | None = None,
    fallback_call: Callable[[], T] | None = None,
) -> T:
    """primary →（可选）fallback 的顺序调用；全部失败映射为 LLM_UNAVAILABLE。"""
    calls: list[tuple[str, Callable[[], T]]] = [(primary_provider, primary_call)]
    fb = (fallback_provider or "").strip().lower()
    if fb and fallback_call is not None and fb != primary_provider.lower():
        calls.append((fb, fallback_call))

    failure_summary: list[dict[str, str]] = []
    last_exc: BaseException | None = None
    for provider_name, call in calls:
        try:
            return _call_provider(provider_name, call)
        except AppError:
            # 取消/超时/预算等运行时错误不应当被当作 provider 故障重试或 fallback
            raise
        except Exception as exc:  # noqa: BLE001 - provider 异常统一做降级处理
            last_exc = exc
            failure_summary.append({"provider": provider_name, "error": type(exc).__name__})
            logger.warning(
                "llm provider 调用失败 provider=%s error=%s",
                provider_name,
                type(exc).__name__,
            )

    raise AppError(
        "LLM 服务暂时不可用，请稍后重试",
        status_code=503,
        code=ErrorCode.LLM_UNAVAILABLE,
        details={
            "providers": [name for name, _ in calls],
            "errors": failure_summary,
        },
    ) from last_exc
