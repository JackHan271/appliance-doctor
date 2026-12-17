# -*- coding: utf-8 -*-
"""测试公共隔离：P0-B07 审计日志默认写到 tmp_path，避免污染仓库。"""
from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest

from app.config import settings


@pytest.fixture(autouse=True)
def _isolate_audit_log(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """默认关闭审计落盘并指向临时路径；需要验证审计的用例自行开启。"""
    monkeypatch.setattr(settings, "audit_log_enabled", False)
    monkeypatch.setattr(settings, "audit_log_path", tmp_path / "audit.jsonl")
    # P1-B04：默认关闭工具审计落盘、Prompt 版本固定 v1，避免用例间泄漏
    monkeypatch.setattr(settings, "tool_audit_enabled", False)
    monkeypatch.setattr(settings, "tool_audit_log_path", tmp_path / "tool_audit.jsonl")
    monkeypatch.setattr(settings, "prompt_version", "v1")
    monkeypatch.setattr(settings, "llm_structured_repair_attempts", 1)


@pytest.fixture(autouse=True)
def _reset_runtime_state() -> Iterator[None]:
    """每个测试前后清理幂等/限流内存降级、熔断器与任务 store（P1-B01/B02）。"""
    from app.runtime import reset_runtime_state
    from app.runtime.jobs import InMemoryJobStore, set_job_store

    reset_runtime_state()
    # 默认注入全新内存任务 store：测试不依赖真实 Redis，也不会跨用例污染
    set_job_store(InMemoryJobStore())
    yield
    reset_runtime_state()
