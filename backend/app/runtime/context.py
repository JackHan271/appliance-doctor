# -*- coding: utf-8 -*-
"""Agent Harness 运行上下文（P1-B01）。

一次诊断运行对应一个 `RunContext`：
- run_id / user_id / thread_id / idempotency_key：可追踪、可关联；
- deadline / token_budget / step_budget：运行预算，超限抛出统一可映射的 AppError；
- cancel_event：协作式取消，节点/LLM 调用前检查；
- over_budget_policy：fail_fast（立即抛错）或 stop_with_error（同样中止，错误信息体现策略）。

通过 contextvars 绑定当前运行，业务代码（图节点、LLM 入口）不必显式透传参数；
没有绑定上下文时所有辅助函数都是 no-op，兼容既有单测/离线脚本直接调用节点。
"""
from __future__ import annotations

import threading
import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any

from ..config import settings
from ..core.errors import AppError, ErrorCode

_VALID_POLICIES = ("fail_fast", "stop_with_error")


class RunContext:
    """单次 Agent 运行的预算、取消与标识上下文。"""

    def __init__(
        self,
        *,
        run_id: str | None = None,
        user_id: str | None = None,
        thread_id: str | None = None,
        timeout_seconds: float | None = None,
        token_budget: int | None = None,
        step_budget: int | None = None,
        over_budget_policy: str | None = None,
        idempotency_key: str | None = None,
        cancel_check: Callable[[], bool] | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        policy = (over_budget_policy or settings.run_over_budget_policy or "fail_fast").strip().lower()
        if policy not in _VALID_POLICIES:
            raise ValueError(f"over_budget_policy 必须是 {_VALID_POLICIES} 之一，收到 {policy!r}")
        self.run_id = run_id or uuid.uuid4().hex[:12]
        self.user_id = user_id
        self.thread_id = thread_id
        self.idempotency_key = idempotency_key
        self.over_budget_policy = policy
        # 跨进程协作取消来源（如 Worker 查 Redis 取消标记）；本地/单测可不传
        self._cancel_check = cancel_check
        self._clock = clock

        timeout = settings.run_timeout_seconds if timeout_seconds is None else timeout_seconds
        self.timeout_seconds = float(timeout or 0.0)
        self.deadline: float | None = (
            self._clock() + self.timeout_seconds if self.timeout_seconds > 0 else None
        )

        self.token_budget = int(settings.run_token_budget if token_budget is None else token_budget)
        self.step_budget = int(settings.run_step_budget if step_budget is None else step_budget)

        self._lock = threading.Lock()
        self._cancel_event = threading.Event()
        self._steps = 0
        self._prompt_tokens = 0
        self._completion_tokens = 0
        self._step_names: list[str] = []
        self.retry_count = 0

    # ---------------------------------------------------------------- 只读状态
    def _externally_cancelled(self) -> bool:
        if self._cancel_check is None:
            return False
        try:
            return bool(self._cancel_check())
        except Exception:  # noqa: BLE001 - 取消信号源故障不应直接打断诊断
            return False

    @property
    def cancelled(self) -> bool:
        return self._cancel_event.is_set() or self._externally_cancelled()

    @property
    def steps(self) -> int:
        with self._lock:
            return self._steps

    @property
    def prompt_tokens(self) -> int:
        with self._lock:
            return self._prompt_tokens

    @property
    def completion_tokens(self) -> int:
        with self._lock:
            return self._completion_tokens

    @property
    def total_tokens(self) -> int:
        with self._lock:
            return self._prompt_tokens + self._completion_tokens

    @property
    def remaining_seconds(self) -> float | None:
        if self.deadline is None:
            return None
        return max(0.0, self.deadline - self._clock())

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "run_id": self.run_id,
                "user_id": self.user_id,
                "thread_id": self.thread_id,
                "idempotency_key": self.idempotency_key,
                "steps": self._steps,
                "step_budget": self.step_budget,
                "prompt_tokens": self._prompt_tokens,
                "completion_tokens": self._completion_tokens,
                "total_tokens": self._prompt_tokens + self._completion_tokens,
                "token_budget": self.token_budget,
                "retry_count": self.retry_count,
                "cancelled": self._cancel_event.is_set() or self._externally_cancelled(),
                "over_budget_policy": self.over_budget_policy,
                "remaining_seconds": self.remaining_seconds,
            }

    # ---------------------------------------------------------------- 预算/取消检查
    def _budget_error(self, message: str, **details: Any) -> AppError:
        payload = {
            "run_id": self.run_id,
            "over_budget_policy": self.over_budget_policy,
            **details,
        }
        if self.over_budget_policy == "stop_with_error":
            message = f"{message}（stop_with_error）"
        return AppError(message, status_code=429, code=ErrorCode.RUN_BUDGET_EXCEEDED, details=payload)

    def check_cancelled(self) -> None:
        if self._cancel_event.is_set() or self._externally_cancelled():
            raise AppError(
                "运行已取消",
                status_code=409,
                code=ErrorCode.RUN_CANCELLED,
                details={"run_id": self.run_id},
            )

    def check_deadline(self) -> None:
        if self.deadline is not None and self._clock() >= self.deadline:
            raise AppError(
                "运行超时，已终止诊断",
                status_code=504,
                code=ErrorCode.RUN_TIMEOUT,
                details={"run_id": self.run_id, "timeout_seconds": self.timeout_seconds},
            )

    def check_ready(self) -> None:
        """LLM/工具调用前统一检查：先取消，再超时。"""
        self.check_cancelled()
        self.check_deadline()

    def before_step(self, name: str = "step") -> int:
        """图节点/工具步骤入口：计步并检查预算。返回当前步数。"""
        self.check_ready()
        with self._lock:
            self._steps += 1
            step_no = self._steps
            self._step_names.append(name)
        if self.step_budget > 0 and step_no > self.step_budget:
            raise self._budget_error(
                f"运行步数超过预算（{self.step_budget}），已终止诊断",
                budget_type="steps",
                step=step_no,
                step_budget=self.step_budget,
                step_name=name,
            )
        return step_no

    def check_token_budget(self, prompt_tokens: int = 0, completion_tokens: int = 0) -> None:
        """检查 token 预算（可在调用前预检或在测试中直接验证）。"""
        used = self.total_tokens
        extra = max(0, int(prompt_tokens or 0)) + max(0, int(completion_tokens or 0))
        if self.token_budget > 0 and used + extra > self.token_budget:
            raise self._budget_error(
                f"运行 token 超过预算（{self.token_budget}），已终止诊断",
                budget_type="tokens",
                used_tokens=used,
                additional_tokens=extra,
                token_budget=self.token_budget,
            )

    def record_llm_usage(self, prompt_tokens: int = 0, completion_tokens: int = 0) -> None:
        """记录一次 LLM 调用的真实/估算 token；超预算时抛 RUN_BUDGET_EXCEEDED。"""
        pt = max(0, int(prompt_tokens or 0))
        ct = max(0, int(completion_tokens or 0))
        with self._lock:
            self._prompt_tokens += pt
            self._completion_tokens += ct
        self.check_token_budget()

    def record_retry(self) -> int:
        with self._lock:
            self.retry_count += 1
            return self.retry_count

    def cancel(self) -> None:
        self._cancel_event.set()


# ---------------------------------------------------------------- contextvars / registry
_current: ContextVar[RunContext | None] = ContextVar("current_run_context", default=None)

_active_runs: dict[str, RunContext] = {}
_active_lock = threading.Lock()


def current_run_context() -> RunContext | None:
    """返回当前协程/线程绑定的 RunContext；未绑定返回 None。"""
    return _current.get()


def set_run_context(ctx: RunContext | None) -> Any:
    """底层设置（返回 contextvars token，调用方负责 reset）；一般用 activate_run。"""
    return _current.set(ctx)


def reset_run_context(token: Any) -> None:
    _current.reset(token)


@contextmanager
def activate_run(ctx: RunContext) -> Iterator[RunContext]:
    """绑定并登记运行上下文；退出时注销并恢复上一个上下文。"""
    token = _current.set(ctx)
    with _active_lock:
        _active_runs[ctx.run_id] = ctx
    try:
        yield ctx
    finally:
        _current.reset(token)
        with _active_lock:
            if _active_runs.get(ctx.run_id) is ctx:
                _active_runs.pop(ctx.run_id, None)


def get_run(run_id: str) -> RunContext | None:
    with _active_lock:
        return _active_runs.get(run_id)


def cancel_run(run_id: str) -> bool:
    """请求取消一个正在运行/已登记的 run；不存在返回 False。"""
    ctx = get_run(run_id)
    if ctx is None:
        return False
    ctx.cancel()
    return True


def active_run_ids() -> list[str]:
    with _active_lock:
        return list(_active_runs)


def before_step(name: str = "step") -> int | None:
    """图节点/工具入口的轻量包装：无当前 RunContext 时 no-op。"""
    ctx = current_run_context()
    if ctx is None:
        return None
    return ctx.before_step(name)
