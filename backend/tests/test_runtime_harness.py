# -*- coding: utf-8 -*-
"""P1-B01 Harness 运行时测试：RunContext、LLM 韧性、幂等键与限流（全部离线）。"""
from __future__ import annotations

from collections.abc import Generator, Iterator
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from app import llm
from app.api.deps import get_db
from app.config import settings
from app.core.errors import AppError, ErrorCode
from app.db import Base
from app.graph import diagnosis as dg
from app.main import create_app
from app.runtime import (
    RunContext,
    acquire_idempotency,
    activate_run,
    active_run_ids,
    before_step,
    cancel_run,
    complete_idempotency,
    current_run_context,
    enforce_rate_limit,
    release_idempotency,
    reset_circuit_breakers,
    run_idempotent_sync,
)
from app.runtime import store as runtime_store
from app.services import jobs as jobs_service
from app.services.diagnosis import run_diagnosis

JWT_SECRET = "test-secret-key-at-least-32-bytes-long"


class FakeRedis:
    """最小 Redis 替身：只实现 store.py 用到的 get/set(nx,ex)/delete/incr/expire。"""

    def __init__(self) -> None:
        self.data: dict[str, str] = {}
        self.ttl: dict[str, int] = {}
        self.deleted: list[str] = []

    def ping(self) -> bool:
        return True

    def get(self, key: str) -> str | None:
        return self.data.get(key)

    def set(self, key: str, value: str, nx: bool = False, ex: int | None = None) -> bool | None:
        if nx and key in self.data:
            return None
        self.data[key] = value
        if ex is not None:
            self.ttl[key] = ex
        return True

    def delete(self, *keys: str) -> int:
        removed = 0
        for key in keys:
            self.deleted.append(key)
            if key in self.data:
                del self.data[key]
                removed += 1
        return removed

    def incr(self, key: str) -> int:
        value = int(self.data.get(key, "0")) + 1
        self.data[key] = str(value)
        return value

    def expire(self, key: str, ttl: int) -> bool:
        self.ttl[key] = ttl
        return True


def _live_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "llm_mode", "live")
    monkeypatch.setattr(settings, "llm_provider", "deepseek")
    monkeypatch.setattr(settings, "cache_enabled", False)
    monkeypatch.setattr(settings, "llm_timeout_seconds", 1.0)
    monkeypatch.setattr(settings, "llm_max_retries", 2)
    monkeypatch.setattr(settings, "llm_retry_wait_seconds", 0.0)
    monkeypatch.setattr(settings, "llm_circuit_fail_max", 10)
    monkeypatch.setattr(settings, "llm_circuit_reset_seconds", 30)
    monkeypatch.setattr(settings, "llm_fallback_provider", "")
    monkeypatch.setattr(settings, "llm_fallback_model", "")
    reset_circuit_breakers()


# ---------------------------------------------------------------- RunContext


def test_run_context_deadline_step_token_budget_and_cancel() -> None:
    now = [100.0]
    ctx = RunContext(timeout_seconds=10, step_budget=2, token_budget=100, clock=lambda: now[0])
    assert ctx.deadline == 110.0
    assert ctx.before_step("a") == 1
    assert ctx.before_step("b") == 2
    with pytest.raises(AppError) as step_exc:
        ctx.before_step("c")
    assert step_exc.value.status_code == 429
    assert step_exc.value.code == ErrorCode.RUN_BUDGET_EXCEEDED
    assert step_exc.value.details["budget_type"] == "steps"
    assert step_exc.value.details["step_name"] == "c"
    assert step_exc.value.details["over_budget_policy"] == "fail_fast"

    ctx.record_llm_usage(60, 30)
    assert ctx.total_tokens == 90
    with pytest.raises(AppError) as token_exc:
        ctx.record_llm_usage(5, 15)
    assert token_exc.value.code == ErrorCode.RUN_BUDGET_EXCEEDED
    assert token_exc.value.details["budget_type"] == "tokens"
    assert token_exc.value.details["used_tokens"] == 110

    now[0] = 110.0
    with pytest.raises(AppError) as timeout_exc:
        ctx.check_deadline()
    assert timeout_exc.value.status_code == 504
    assert timeout_exc.value.code == ErrorCode.RUN_TIMEOUT
    assert timeout_exc.value.details["run_id"] == ctx.run_id

    soft = RunContext(step_budget=0, token_budget=10, over_budget_policy="stop_with_error")
    with pytest.raises(AppError) as policy_exc:
        soft.record_llm_usage(10, 10)
    assert policy_exc.value.details["over_budget_policy"] == "stop_with_error"
    assert "stop_with_error" in policy_exc.value.message


def test_run_context_activation_registry_and_cancel_run() -> None:
    ctx = RunContext(user_id="u-1", thread_id="t-1")
    assert current_run_context() is None
    with activate_run(ctx):
        assert current_run_context() is ctx
        assert ctx.run_id in active_run_ids()
        assert cancel_run(ctx.run_id) is True
        assert ctx.cancelled is True
        with pytest.raises(AppError) as exc:
            ctx.check_cancelled()
        assert exc.value.status_code == 409
        assert exc.value.code == ErrorCode.RUN_CANCELLED
    assert current_run_context() is None
    assert cancel_run(ctx.run_id) is False
    assert active_run_ids() == []


def test_before_step_noop_without_context_and_graph_counts_steps(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert before_step("diagnose") is None

    ctx = RunContext(step_budget=1)
    with activate_run(ctx), pytest.raises(AppError) as exc:
        dg.diagnose({"brand": "海尔", "symptom": "不制冷", "fault_code": "E1"})
    assert exc.value.code == ErrorCode.RUN_BUDGET_EXCEEDED
    assert exc.value.details["step_name"] == "tool.lookup_fault_code"


def test_llm_mock_checks_runtime_cancel_and_token_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "llm_mode", "mock")

    called: list[str] = []

    def fake_mock(*args: Any, **kwargs: Any) -> str:
        called.append("mock")
        return "{}"

    monkeypatch.setattr(llm.offline, "mock_llm_text", fake_mock)

    cancelled = RunContext(token_budget=1000)
    cancelled.cancel()
    with activate_run(cancelled), pytest.raises(AppError) as cancel_exc:
        llm.chat("hello")
    assert cancel_exc.value.code == ErrorCode.RUN_CANCELLED
    assert called == []

    budget = RunContext(token_budget=1)
    with activate_run(budget), pytest.raises(AppError) as budget_exc:
        llm.chat("hello")
    assert budget_exc.value.code == ErrorCode.RUN_BUDGET_EXCEEDED
    assert budget.total_tokens > 1
    assert called == ["mock"]


def test_service_creates_run_context_returns_run_id_and_cleans_on_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, Any] = {}

    def fake_invoke(initial: dict, config: dict) -> dict:
        ctx = current_run_context()
        assert ctx is not None
        captured["run_id"] = ctx.run_id
        captured["user_id"] = ctx.user_id
        captured["thread_id"] = ctx.thread_id
        return {
            "diagnosis": "冷藏室传感器故障，建议联系售后。",
            "safety_level": "red",
            "safety_check": "red",
            "hypotheses": ["传感器故障"],
            "evidence": ["故障码 E1：传感器故障"],
            "citations": [],
            "turn": 1,
        }

    monkeypatch.setattr(dg, "graph", SimpleNamespace(invoke=fake_invoke))
    result = run_diagnosis({"brand": "海尔", "symptom": "不制冷", "user_id": "u-9"})
    assert result["status"] == "done"
    assert result["run_id"] == captured["run_id"]
    assert captured["user_id"] == "u-9"
    assert captured["thread_id"] == result["thread_id"]
    assert current_run_context() is None
    assert active_run_ids() == []

    def boom_invoke(initial: dict, config: dict) -> dict:
        raise AppError("运行超时，已终止诊断", status_code=504, code=ErrorCode.RUN_TIMEOUT)

    monkeypatch.setattr(dg, "graph", SimpleNamespace(invoke=boom_invoke))
    with pytest.raises(AppError) as exc:
        run_diagnosis({"brand": "海尔", "symptom": "不制冷"})
    assert exc.value.code == ErrorCode.RUN_TIMEOUT
    assert current_run_context() is None
    assert active_run_ids() == []


# ---------------------------------------------------------------- LLM 韧性


def test_live_llm_retries_transient_error_then_succeeds(monkeypatch: pytest.MonkeyPatch) -> None:
    _live_settings(monkeypatch)
    monkeypatch.setattr(settings, "llm_max_retries", 2)
    calls = {"n": 0}

    def fake_deepseek(prompt: str, system: str | None, temperature: float, model: str):
        calls["n"] += 1
        if calls["n"] < 3:
            raise httpx.ConnectTimeout("connect timeout")
        return "retry-ok", 10, 5

    monkeypatch.setattr(llm, "_chat_deepseek", fake_deepseek)
    ctx = RunContext(token_budget=1000)
    with activate_run(ctx):
        out = llm.chat("retry-prompt-1", system="s", temperature=0.0)
    assert out == "retry-ok"
    assert calls["n"] == 3
    assert ctx.retry_count == 2
    assert ctx.total_tokens == 15


def test_live_llm_fallback_to_secondary_provider(monkeypatch: pytest.MonkeyPatch) -> None:
    _live_settings(monkeypatch)
    monkeypatch.setattr(settings, "llm_max_retries", 1)
    monkeypatch.setattr(settings, "llm_fallback_provider", "anthropic")
    monkeypatch.setattr(settings, "claude_model", "claude-fallback-test")
    calls: dict[str, int] = {"deepseek": 0, "anthropic": 0}
    fallback_models: list[str] = []

    def bad_deepseek(prompt: str, system: str | None, temperature: float, model: str):
        calls["deepseek"] += 1
        raise httpx.ReadTimeout("timeout")

    def good_anthropic(prompt: str, system: str | None, temperature: float, model: str):
        calls["anthropic"] += 1
        fallback_models.append(model)
        return "fallback-ok", 4, 2

    monkeypatch.setattr(llm, "_chat_deepseek", bad_deepseek)
    monkeypatch.setattr(llm, "_chat_anthropic", good_anthropic)
    ctx = RunContext(token_budget=1000)
    with activate_run(ctx):
        out = llm.chat("fallback-prompt-1", system="s", temperature=0.0)
    assert out == "fallback-ok"
    assert calls["deepseek"] == 2  # 1 次 + 1 次重试
    assert calls["anthropic"] == 1
    assert fallback_models == ["claude-fallback-test"]
    assert ctx.retry_count == 1
    assert ctx.total_tokens == 6


def test_live_llm_all_fail_circuit_opens_and_non_transient_not_retried(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _live_settings(monkeypatch)
    monkeypatch.setattr(settings, "llm_max_retries", 0)
    monkeypatch.setattr(settings, "llm_circuit_fail_max", 1)
    calls = {"n": 0}

    def always_timeout(prompt: str, system: str | None, temperature: float, model: str):
        calls["n"] += 1
        raise httpx.ConnectError("down")

    monkeypatch.setattr(llm, "_chat_deepseek", always_timeout)
    for expected_calls in (1, 1):
        with pytest.raises(AppError) as exc:
            llm.chat("circuit-prompt-1")
        assert exc.value.status_code == 503
        assert exc.value.code == ErrorCode.LLM_UNAVAILABLE
        assert exc.value.details["providers"] == ["deepseek"]
        assert calls["n"] == expected_calls
    # 第二次请求直接命中打开的熔断器，不再调用 provider

    reset_circuit_breakers()
    monkeypatch.setattr(settings, "llm_circuit_fail_max", 10)
    monkeypatch.setattr(settings, "llm_max_retries", 2)

    def bad_request(prompt: str, system: str | None, temperature: float, model: str):
        calls["n"] += 1
        raise ValueError("bad request")

    monkeypatch.setattr(llm, "_chat_deepseek", bad_request)
    before = calls["n"]
    with pytest.raises(AppError) as exc:
        llm.chat("non-transient-prompt-1")
    assert exc.value.code == ErrorCode.LLM_UNAVAILABLE
    assert calls["n"] == before + 1  # 非瞬态错误不重试


def test_mock_mode_bypasses_resilience_and_live_providers(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "llm_mode", "mock")
    monkeypatch.setattr(settings, "llm_fallback_provider", "anthropic")

    def forbidden(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("离线 mock 不应调用真实 provider")

    monkeypatch.setattr(llm, "_chat_deepseek", forbidden)
    monkeypatch.setattr(llm, "_chat_anthropic", forbidden)
    out = llm.chat("mock-prompt")
    assert "safety_level" in out  # 确定性 mock 诊断 JSON


# ---------------------------------------------------------------- 幂等


def test_idempotency_memory_replay_isolation_and_release() -> None:
    calls = {"n": 0}

    def work() -> dict[str, Any]:
        calls["n"] += 1
        return {"status": "done", "n": calls["n"]}

    first = run_idempotent_sync("u-1", "key-1", work)
    second = run_idempotent_sync("u-1", "key-1", work)
    assert first == second == {"status": "done", "n": 1}
    assert calls["n"] == 1

    # 用户隔离：不同 user 的相同 key 互不影响
    other = run_idempotent_sync("u-2", "key-1", work)
    assert other["n"] == 2

    # 执行失败释放占位，允许同 key 重试
    def boom() -> str:
        raise RuntimeError("boom")

    with pytest.raises(RuntimeError):
        run_idempotent_sync("u-3", "key-2", boom)
    assert run_idempotent_sync("u-3", "key-2", lambda: "recovered") == "recovered"

    # 处理中返回 409 IDEMPOTENCY_IN_PROGRESS
    state, cached = acquire_idempotency("u-4", "key-3")
    assert (state, cached) == ("acquired", None)
    with pytest.raises(AppError) as exc:
        acquire_idempotency("u-4", "key-3")
    assert exc.value.status_code == 409
    assert exc.value.code == ErrorCode.IDEMPOTENCY_IN_PROGRESS
    release_idempotency("u-4", "key-3")
    assert acquire_idempotency("u-4", "key-3")[0] == "acquired"


def test_idempotency_redis_uses_prefix_and_never_touches_checkpoint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeRedis()
    fake.data["checkpoint:thread-1"] = "keep-me"
    monkeypatch.setattr(runtime_store, "_get_redis", lambda: fake)

    state, cached = acquire_idempotency("u-1", "idem-key")
    assert (state, cached) == ("acquired", None)
    idem_keys = [k for k in fake.data if k.startswith(runtime_store.IDEM_PREFIX)]
    assert len(idem_keys) == 1
    assert fake.ttl[idem_keys[0]] == settings.idempotency_ttl_seconds
    assert fake.data["checkpoint:thread-1"] == "keep-me"

    complete_idempotency("u-1", "idem-key", {"status": "done", "ok": True})
    state2, cached2 = acquire_idempotency("u-1", "idem-key")
    assert state2 == "completed"
    assert cached2 == {"status": "done", "ok": True}

    # 失败释放只删 idem 键
    acquire_idempotency("u-2", "fail-key")
    release_idempotency("u-2", "fail-key")
    assert fake.data["checkpoint:thread-1"] == "keep-me"
    assert all(k.startswith(runtime_store.IDEM_PREFIX) or k.startswith("checkpoint:")
               for k in fake.deleted)


# ---------------------------------------------------------------- 限流


def test_rate_limit_memory_and_retry_after_header(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "rate_limit_per_minute", 2)
    monkeypatch.setattr(settings, "rate_limit_window_seconds", 60)

    first = enforce_rate_limit("scope", "u-1")
    second = enforce_rate_limit("scope", "u-1")
    assert first["allowed"] and second["allowed"]
    assert first["remaining"] == 1
    assert second["remaining"] == 0

    with pytest.raises(AppError) as exc:
        enforce_rate_limit("scope", "u-1")
    assert exc.value.status_code == 429
    assert exc.value.code == ErrorCode.RATE_LIMITED
    assert exc.value.headers is not None
    assert int(exc.value.headers["Retry-After"]) >= 1

    # 不同用户独立计数
    assert enforce_rate_limit("scope", "u-2")["allowed"] is True


def test_rate_limit_fake_redis_prefix_and_checkpoint_safe(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeRedis()
    fake.data["checkpoint:thread-9"] = "keep-me"
    monkeypatch.setattr(runtime_store, "_get_redis", lambda: fake)
    monkeypatch.setattr(settings, "rate_limit_per_minute", 1)
    monkeypatch.setattr(settings, "rate_limit_window_seconds", 60)

    assert enforce_rate_limit("scope", "u-1")["allowed"] is True
    with pytest.raises(AppError) as exc:
        enforce_rate_limit("scope", "u-1")
    assert exc.value.code == ErrorCode.RATE_LIMITED
    assert any(k.startswith(runtime_store.RATE_PREFIX) for k in fake.data)
    assert fake.data["checkpoint:thread-9"] == "keep-me"


# ---------------------------------------------------------------- API 集成


@pytest.fixture
def api_client(monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    monkeypatch.setattr(settings, "jwt_secret", JWT_SECRET)
    monkeypatch.setattr(settings, "rate_limit_per_minute", 120)
    monkeypatch.setattr(settings, "rate_limit_window_seconds", 60)
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    testing_session_local = sessionmaker(bind=engine, autoflush=False)
    app = create_app()

    def override_get_db() -> Generator[Session, None, None]:
        db = testing_session_local()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = override_get_db
    client = TestClient(app)
    try:
        yield client
    finally:
        client.close()
        app.dependency_overrides.clear()
        jobs_service.reset_jobs_state()
        Base.metadata.drop_all(engine)
        engine.dispose()


def _guest_headers(client: TestClient) -> dict[str, str]:
    response = client.post("/api/auth/guest")
    assert response.status_code == 200
    return {"Authorization": f"Bearer {response.json()['access_token']}"}


def test_api_diagnose_idempotency_reuses_result_without_reexecuting(
    api_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = {"n": 0}

    def fake_run(payload: dict) -> dict:
        calls["n"] += 1
        return {
            "status": "done",
            "thread_id": "thread-idem",
            "run_id": f"run-{calls['n']}",
            "diagnosis": "ok",
            "safety_level": "green",
            "hypotheses": [],
            "trace": None,
        }

    monkeypatch.setattr("app.api.routes.diagnose.run_diagnosis", fake_run)
    headers = {**_guest_headers(api_client), "Idempotency-Key": "same-key"}
    payload = {"brand": "海尔", "symptom": "门封条不严"}

    first = api_client.post("/api/diagnose", json=payload, headers=headers)
    second = api_client.post("/api/diagnose", json=payload, headers=headers)
    assert first.status_code == 200 and second.status_code == 200
    assert first.json()["run_id"] == second.json()["run_id"] == "run-1"
    assert calls["n"] == 1

    third = api_client.post(
        "/api/diagnose",
        json=payload,
        headers={**_guest_headers(api_client), "Idempotency-Key": "other-key"},
    )
    assert third.status_code == 200
    assert calls["n"] == 2


def test_api_submit_idempotency_and_rate_limit_and_error_mapping(
    api_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = {"n": 0}

    async def fake_submit(payload: dict, user_id: str) -> dict:
        calls["n"] += 1
        return {
            "job_id": f"job-{calls['n']}",
            "status": "queued",
            "poll": f"/api/diagnose/job/job-{calls['n']}",
        }

    monkeypatch.setattr(jobs_service, "submit_job", fake_submit)
    headers = {**_guest_headers(api_client), "Idempotency-Key": "submit-key"}
    payload = {"brand": "海尔", "symptom": "不制冷"}
    first = api_client.post("/api/diagnose/submit", json=payload, headers=headers)
    second = api_client.post("/api/diagnose/submit", json=payload, headers=headers)
    assert first.status_code == 200 and second.status_code == 200
    assert first.json()["job_id"] == second.json()["job_id"] == "job-1"
    assert calls["n"] == 1

    # 限流：429 + Retry-After
    monkeypatch.setattr(settings, "rate_limit_per_minute", 1)
    monkeypatch.setattr(
        "app.api.routes.diagnose.run_diagnosis",
        lambda payload: {
            "status": "done",
            "thread_id": "t",
            "run_id": "r",
            "diagnosis": "ok",
            "safety_level": "green",
            "hypotheses": [],
            "trace": None,
        },
    )
    rate_headers = _guest_headers(api_client)
    ok = api_client.post("/api/diagnose", json=payload, headers=rate_headers)
    assert ok.status_code == 200
    limited = api_client.post("/api/diagnose", json=payload, headers=rate_headers)
    assert limited.status_code == 429
    body = limited.json()
    assert body["code"] == ErrorCode.RATE_LIMITED
    assert body["request_id"]
    assert int(limited.headers["Retry-After"]) >= 1

    # 运行时错误映射为统一错误体
    monkeypatch.setattr(settings, "rate_limit_per_minute", 0)
    monkeypatch.setattr(
        "app.api.routes.diagnose.run_diagnosis",
        lambda payload: (_ for _ in ()).throw(
            AppError("运行超时，已终止诊断", status_code=504, code=ErrorCode.RUN_TIMEOUT)
        ),
    )
    timeout_resp = api_client.post(
        "/api/diagnose", json=payload, headers=_guest_headers(api_client)
    )
    assert timeout_resp.status_code == 504
    assert timeout_resp.json()["code"] == ErrorCode.RUN_TIMEOUT
    assert timeout_resp.headers["X-Request-ID"] == timeout_resp.json()["request_id"]
