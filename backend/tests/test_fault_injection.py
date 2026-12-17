# -*- coding: utf-8 -*-
"""P1-B08 失败模式矩阵与故障注入测试（全部离线，不联网、不需要真实外部服务）。

覆盖：LLM 超时/429/5xx/4xx/非法 JSON/空输出、RunContext 超时映射、
Redis 挂（缓存/幂等/限流/checkpointer/任务 store/诊断可用性）、
Milvus 挂（RAG 降级/健康探针）、PostgreSQL 挂（统一 503、不泄露连接串、诊断主链路不依赖 DB）。
"""
from __future__ import annotations

import json
import time
from collections.abc import Iterator
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from langgraph.checkpoint.memory import MemorySaver
from sqlalchemy.exc import OperationalError

from app import cache, llm, rag
from app import db as app_db
from app.api.deps import get_db
from app.config import BASE_DIR, settings
from app.core.errors import AppError, ErrorCode
from app.graph import diagnosis as dg
from app.main import create_app
from app.runtime import jobs as runtime_jobs
from app.runtime import reset_runtime_state, run_idempotent_sync
from app.runtime import store as runtime_store
from app.runtime.resilience import reset_circuit_breakers
from app.safety import SAFE_RED_DIAGNOSIS
from app.services import ops as ops_service
from app.worker import main as worker_main

JWT_SECRET = "test-secret-key-at-least-32-bytes-long"
ADMIN_KEY = "test-admin-key"
E1_PAYLOAD = {
    "brand": "海尔",
    "category": "refrigerator",
    "symptom": "冷藏室不制冷，屏幕显示 E1",
    "fault_code": "E1",
}
DIAG_JSON = json.dumps(
    {
        "hypotheses": ["冷藏室传感器故障"],
        "need_more_info": False,
        "question": None,
        "diagnosis": "可能是冷藏室传感器故障，请联系官方售后检修。",
        "safety_level": "red",
    },
    ensure_ascii=False,
)


# ---------------------------------------------------------------- helpers


def _guest_headers(client: TestClient) -> dict[str, str]:
    resp = client.post("/api/auth/guest")
    assert resp.status_code == 200, resp.text
    return {"Authorization": f"Bearer {resp.json()['access_token']}"}


@pytest.fixture
def api_client(monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    """最小离线 TestClient：不触发 lifespan，不连接真实外部服务。"""
    monkeypatch.setattr(settings, "jwt_secret", JWT_SECRET)
    monkeypatch.setattr(settings, "admin_api_key", ADMIN_KEY)
    monkeypatch.setattr(settings, "rate_limit_per_minute", 120)
    monkeypatch.setattr(settings, "rate_limit_window_seconds", 60)
    monkeypatch.setattr(settings, "run_timeout_seconds", 120)
    monkeypatch.setattr(settings, "run_token_budget", 60000)
    monkeypatch.setattr(settings, "run_step_budget", 40)
    app = create_app()
    client = TestClient(app, raise_server_exceptions=False)
    try:
        yield client
    finally:
        client.close()
        app.dependency_overrides.clear()


def _offline_diagnose_env(monkeypatch: pytest.MonkeyPatch, *, patch_memory: bool = True) -> None:
    monkeypatch.setattr(settings, "llm_mode", "mock")
    monkeypatch.setattr(settings, "embedding_mode", "mock")
    monkeypatch.setattr(settings, "rerank_mode", "mock")
    monkeypatch.setattr(settings, "cache_enabled", False)
    monkeypatch.setattr(settings, "data_dir", BASE_DIR.parent / "data")
    monkeypatch.setattr(dg, "retrieve", None)
    if patch_memory:
        monkeypatch.setattr(dg, "load_memories", lambda user_id, limit=20: [])
        monkeypatch.setattr(dg, "remember_from_conversation", lambda *a, **k: 0)


def _live_llm_env(
    monkeypatch: pytest.MonkeyPatch,
    *,
    max_retries: int = 1,
    fail_max: int = 100,
    fallback: str = "",
) -> None:
    monkeypatch.setattr(settings, "llm_mode", "live")
    monkeypatch.setattr(settings, "llm_provider", "deepseek")
    monkeypatch.setattr(settings, "cache_enabled", False)
    monkeypatch.setattr(settings, "llm_timeout_seconds", 1.0)
    monkeypatch.setattr(settings, "llm_max_retries", max_retries)
    monkeypatch.setattr(settings, "llm_retry_wait_seconds", 0.0)
    monkeypatch.setattr(settings, "llm_circuit_fail_max", fail_max)
    monkeypatch.setattr(settings, "llm_circuit_reset_seconds", 30)
    monkeypatch.setattr(settings, "llm_fallback_provider", fallback)
    monkeypatch.setattr(settings, "llm_fallback_model", "")
    monkeypatch.setattr(settings, "llm_structured_repair_attempts", 0)
    reset_circuit_breakers()


class _StatusError(Exception):
    def __init__(self, status_code: int, detail: str = "provider failure") -> None:
        super().__init__(detail)
        self.status_code = status_code


class _PingFailRedis:
    """连接可用但 ping 失败的 Redis 替身；记录是否在故障后被误操作。"""

    def __init__(self) -> None:
        self.data = {"checkpoint:thread-9": "keep-me", "cache:llm:old": "stale"}
        self.called_after_ping: list[str] = []

    def ping(self) -> bool:
        raise ConnectionError("redis down secret://127.0.0.1:6399")

    def __getattr__(self, name: str) -> Any:
        def _boom(*args: Any, **kwargs: Any) -> Any:
            self.called_after_ping.append(name)
            raise AssertionError(f"Redis 故障后不应调用 {name}")

        return _boom


# ---------------------------------------------------------------- LLM faults


def test_llm_timeout_retries_exhausted_returns_503_without_leaking(
    api_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _offline_diagnose_env(monkeypatch)
    monkeypatch.setattr(dg, "retrieve", lambda *a, **k: [])  # 显式禁用 RAG
    _live_llm_env(monkeypatch, max_retries=1)
    calls: list[int] = []

    def _timeout(*args: Any, **kwargs: Any) -> tuple[str, int, int]:
        calls.append(1)
        raise httpx.TimeoutException(
            "secret-provider-timeout postgresql://user:supersecret@db:5432/appliance_doctor"
        )

    monkeypatch.setattr(llm, "_chat_deepseek", _timeout)
    headers = _guest_headers(api_client)
    response = api_client.post("/api/diagnose", json=E1_PAYLOAD, headers=headers)

    assert response.status_code == 503
    body = response.json()
    assert body["code"] == ErrorCode.LLM_UNAVAILABLE
    assert body["message"] == "LLM 服务暂时不可用，请稍后重试"
    assert body["request_id"] and response.headers["X-Request-ID"] == body["request_id"]
    assert len(calls) == 2  # max_retries=1 => 首次 + 1 次重试，有限重试
    text = response.text
    for leaked in ("secret-provider-timeout", "supersecret", "postgresql://", "Traceback", "sk-"):
        assert leaked not in text


def test_llm_fallback_provider_recovers_after_primary_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _live_llm_env(monkeypatch, max_retries=1, fallback="anthropic")
    primary_calls: list[int] = []
    fallback_calls: list[int] = []

    def _primary_timeout(*args: Any, **kwargs: Any) -> tuple[str, int, int]:
        primary_calls.append(1)
        raise httpx.TimeoutException("primary timeout")

    def _fallback_ok(*args: Any, **kwargs: Any) -> tuple[str, int, int]:
        fallback_calls.append(1)
        return DIAG_JSON, 11, 7

    monkeypatch.setattr(llm, "_chat_deepseek", _primary_timeout)
    monkeypatch.setattr(llm, "_chat_anthropic", _fallback_ok)

    assert llm.chat("请诊断", system="sys") == DIAG_JSON
    assert len(primary_calls) == 2  # primary 有限重试
    assert fallback_calls == [1]  # fallback 成功且只调用一次


def test_llm_429_5xx_retry_bounded_and_4xx_not_retried(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 429 两次后成功：max_retries=2 => 最多 3 次尝试
    _live_llm_env(monkeypatch, max_retries=2)
    calls: list[int] = []

    def _flaky_429(*args: Any, **kwargs: Any) -> tuple[str, int, int]:
        calls.append(1)
        if len(calls) < 3:
            raise _StatusError(429)
        return "ok", 1, 2

    monkeypatch.setattr(llm, "_chat_deepseek", _flaky_429)
    assert llm.chat("hello") == "ok"
    assert len(calls) == 3

    # 503 一直失败：有限重试后映射 LLM_UNAVAILABLE 503
    reset_circuit_breakers()
    _live_llm_env(monkeypatch, max_retries=1)
    calls_503: list[int] = []

    def _always_503(*args: Any, **kwargs: Any) -> tuple[str, int, int]:
        calls_503.append(1)
        raise _StatusError(503, "upstream unavailable secret-key=sk-hidden")

    monkeypatch.setattr(llm, "_chat_deepseek", _always_503)
    with pytest.raises(AppError) as exc_503:
        llm.chat("hello")
    assert exc_503.value.status_code == 503
    assert exc_503.value.code == ErrorCode.LLM_UNAVAILABLE
    assert len(calls_503) == 2
    assert "sk-hidden" not in str(exc_503.value.details)

    # 400 非瞬态：不重试，只调用一次
    reset_circuit_breakers()
    _live_llm_env(monkeypatch, max_retries=2)
    calls_400: list[int] = []

    def _always_400(*args: Any, **kwargs: Any) -> tuple[str, int, int]:
        calls_400.append(1)
        raise _StatusError(400, "bad request")

    monkeypatch.setattr(llm, "_chat_deepseek", _always_400)
    with pytest.raises(AppError) as exc_400:
        llm.chat("hello")
    assert exc_400.value.code == ErrorCode.LLM_UNAVAILABLE
    assert len(calls_400) == 1


def test_run_deadline_exceeded_maps_to_504_without_stack(
    api_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _offline_diagnose_env(monkeypatch)
    monkeypatch.setattr(settings, "run_timeout_seconds", 0.02)
    monkeypatch.setattr(settings, "llm_structured_repair_attempts", 1)

    def _slow_chat(*args: Any, **kwargs: Any) -> str:
        time.sleep(0.08)  # 超过 RunContext deadline；下一节点 before_step 检查应抛 RUN_TIMEOUT
        return DIAG_JSON

    monkeypatch.setattr(dg, "chat", _slow_chat)
    headers = _guest_headers(api_client)
    response = api_client.post("/api/diagnose", json=E1_PAYLOAD, headers=headers)

    assert response.status_code == 504
    body = response.json()
    assert body["code"] == ErrorCode.RUN_TIMEOUT
    assert body["request_id"]
    assert "Traceback" not in response.text and "slow_chat" not in response.text


@pytest.mark.parametrize("bad_output", ["这不是 JSON", "", "null", "[]"])
def test_llm_invalid_or_empty_output_fails_closed_red_not_500(
    monkeypatch: pytest.MonkeyPatch, bad_output: str
) -> None:
    from app.services.diagnosis import run_diagnosis

    monkeypatch.setattr(settings, "llm_mode", "mock")
    monkeypatch.setattr(settings, "embedding_mode", "mock")
    monkeypatch.setattr(settings, "rerank_mode", "mock")
    monkeypatch.setattr(settings, "cache_enabled", False)
    monkeypatch.setattr(settings, "llm_structured_repair_attempts", 1)
    monkeypatch.setattr(settings, "data_dir", BASE_DIR.parent / "data")
    monkeypatch.setattr(dg, "retrieve", None)
    monkeypatch.setattr(dg, "load_memories", lambda user_id, limit=20: [])
    monkeypatch.setattr(dg, "remember_from_conversation", lambda *a, **k: 0)
    calls: list[int] = []

    def _bad_chat(*args: Any, **kwargs: Any) -> str:
        calls.append(1)
        return bad_output

    monkeypatch.setattr(dg, "chat", _bad_chat)
    result = run_diagnosis({"brand": "海尔", "category": "refrigerator", "symptom": "冷藏室不制冷"})

    assert result["status"] == "done"
    assert result["safety_level"] == "red"
    assert result["diagnosis"].startswith(SAFE_RED_DIAGNOSIS)
    assert len(calls) == 2  # 首次 + 最多一次格式修复，不会无限调用


# ---------------------------------------------------------------- Redis faults


def test_redis_outage_cache_store_checkpointer_and_job_store_fall_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = _PingFailRedis()
    monkeypatch.setattr(settings, "redis_url", "redis://127.0.0.1:6399/0")
    monkeypatch.setattr("redis.from_url", lambda *a, **k: fake)
    monkeypatch.setattr(settings, "cache_enabled", True)

    # 保存并重置 cache 模块级连接状态
    old = (cache._redis_checked, cache._redis, cache._memory)
    cache._redis_checked, cache._redis, cache._memory = False, None, None
    reset_runtime_state()
    runtime_jobs.reset_job_store()
    try:
        # 缓存降级内存，不访问故障 Redis
        cache.set("llm:fault-test", "value")
        assert cache.get("llm:fault-test") == "value"
        assert cache.stats()["backend"] == "memory"

        # 幂等与限流降级内存
        calls: list[int] = []

        def _work() -> dict:
            calls.append(1)
            return {"ok": True}

        assert run_idempotent_sync("user-1", "fault-key", _work) == {"ok": True}
        assert run_idempotent_sync("user-1", "fault-key", _work) == {"ok": True}
        assert calls == [1]
        runtime_store.enforce_rate_limit("POST /api/diagnose", "user-1", limit=1, window_seconds=60)
        with pytest.raises(AppError) as exc:
            runtime_store.enforce_rate_limit(
                "POST /api/diagnose", "user-1", limit=1, window_seconds=60
            )
        assert exc.value.status_code == 429 and exc.value.code == ErrorCode.RATE_LIMITED
    finally:
        cache._redis_checked, cache._redis, cache._memory = old

    assert fake.called_after_ping == []
    assert fake.data["checkpoint:thread-9"] == "keep-me"

    # Checkpointer 回退 MemorySaver
    import langgraph.checkpoint.redis as redis_checkpoint

    class _BrokenRedisSaver:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            raise ConnectionError("redis down")

    monkeypatch.setattr(redis_checkpoint, "RedisSaver", _BrokenRedisSaver)
    assert isinstance(dg.make_checkpointer(), MemorySaver)
    before_graph = dg.graph
    assert dg.init_graph_with_redis() is False
    assert dg.graph is before_graph

    # 任务 store 回退 InMemoryJobStore
    def _broken_from_url(*args: Any, **kwargs: Any) -> Any:
        raise ConnectionError("redis down")

    monkeypatch.setattr(
        runtime_jobs.RedisJobStore, "from_url", classmethod(lambda cls, *a, **k: _broken_from_url())
    )
    store = runtime_jobs.get_job_store()
    assert isinstance(store, runtime_jobs.InMemoryJobStore)
    runtime_jobs.reset_job_store()


def test_redis_outage_api_diagnose_survives_and_readiness_reports_503(
    api_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _offline_diagnose_env(monkeypatch)
    fake = _PingFailRedis()
    monkeypatch.setattr(settings, "redis_url", "redis://127.0.0.1:6399/0")
    monkeypatch.setattr("redis.from_url", lambda *a, **k: fake)
    # 只验证 Redis 故障；隔离 DB/Milvus 健康检查
    monkeypatch.setattr(ops_service, "_check_database", lambda: {"ok": True})
    monkeypatch.setattr(ops_service, "_check_vectordb", lambda: {"ok": True})

    headers = _guest_headers(api_client)
    response = api_client.post("/api/diagnose", json=E1_PAYLOAD, headers=headers)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "done"
    assert body["safety_level"] == "red"

    live = api_client.get("/health/live")
    assert live.status_code == 200 and live.json() == {"status": "ok"}

    ready = api_client.get("/health/ready")
    assert ready.status_code == 503
    ready_body = ready.json()
    assert ready_body["ok"] is False
    assert ready_body["checks"]["redis"]["ok"] is False
    assert ready_body["checks"]["database"]["ok"] is True
    assert "redis down" not in ready.text and "Traceback" not in ready.text
    assert fake.data["checkpoint:thread-9"] == "keep-me"


def test_queue_redis_outage_worker_requires_redis(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(settings, "redis_url", "")
    with pytest.raises(RuntimeError, match="REDIS_URL"):
        runtime_jobs.create_redis_job_store()
    assert worker_main([]) == 2
    captured = capsys.readouterr()
    assert "REDIS_URL" in captured.err


# ---------------------------------------------------------------- Milvus faults


def test_milvus_outage_rag_degrades_and_diagnose_still_responds(
    api_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _offline_diagnose_env(monkeypatch)

    def _milvus_down(*args: Any, **kwargs: Any) -> Any:
        raise ConnectionError("milvus down secret://10.0.0.9:19530")

    monkeypatch.setattr(rag, "embed_texts", _milvus_down)
    monkeypatch.setattr(rag, "search", _milvus_down)
    monkeypatch.setattr(rag, "all_texts", _milvus_down)
    old_bm25 = (dict(rag._bm25), set(rag._bm25_tried))
    rag._bm25.clear()
    rag._bm25_tried.clear()
    try:
        assert rag.retrieve_hits("冷藏室不制冷 E1") == []
        assert rag.retrieve("冷藏室不制冷 E1") == []
    finally:
        rag._bm25, rag._bm25_tried = old_bm25

    headers = _guest_headers(api_client)
    response = api_client.post("/api/diagnose", json=E1_PAYLOAD, headers=headers)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "done"
    assert body["safety_level"] == "red"
    # 故障码查表仍是确定性证据，因此引用仍可追溯
    assert body["citations"] and body["evidence_status"] == "supported"
    assert "milvus down" not in response.text and "10.0.0.9" not in response.text

    # Milvus 健康检查失败：错误细节仅暴露异常类型
    from app import vectordb

    monkeypatch.setattr(
        vectordb,
        "health",
        lambda: (_ for _ in ()).throw(RuntimeError("milvus down secret://10.0.0.9:19530")),
    )
    monkeypatch.setattr(ops_service, "_check_database", lambda: {"ok": True})
    monkeypatch.setattr(ops_service, "_check_redis", lambda: {"ok": True, "configured": False})
    ready = api_client.get("/health/ready")
    assert ready.status_code == 503
    ready_body = ready.json()
    assert ready_body["checks"]["vectordb"]["ok"] is False
    assert ready_body["checks"]["vectordb"]["error_type"] == "RuntimeError"
    assert "secret://10.0.0.9" not in ready.text and "Traceback" not in ready.text
    assert api_client.get("/health/live").status_code == 200


def test_vectordb_health_sanitizes_connection_error(monkeypatch: pytest.MonkeyPatch) -> None:
    from app import vectordb

    def _boom() -> Any:
        raise ConnectionError("milvus secret://10.0.0.9:19530")

    monkeypatch.setattr(vectordb, "get_client", _boom)
    result = vectordb.health()
    assert result == {"ok": False, "error_type": "ConnectionError"}
    assert "secret" not in json.dumps(result)


# ---------------------------------------------------------------- DB faults


def test_db_outage_crud_and_feedback_return_503_without_leaking(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "jwt_secret", JWT_SECRET)
    monkeypatch.setattr(settings, "admin_api_key", ADMIN_KEY)
    secret_detail = "connection refused postgresql://postgres:supersecret@db:5432/appliance_doctor"
    app = create_app()

    def _broken_db() -> Iterator[Any]:
        raise OperationalError("SELECT 1", {}, Exception(secret_detail))
        yield  # pragma: no cover

    app.dependency_overrides[get_db] = _broken_db
    client = TestClient(app, raise_server_exceptions=False)
    try:
        headers = _guest_headers(client)
        for path, payload in (
            ("GET", None),
            ("POST", {"brand": "海尔", "model": "BCD-470", "category": "冰箱", "category_en": "refrigerator"}),
        ):
            if path == "GET":
                resp = client.get("/api/appliances", headers=headers)
            else:
                resp = client.post("/api/appliances", json=payload, headers=headers)
            assert resp.status_code == 503, resp.text
            body = resp.json()
            assert body["code"] == ErrorCode.SERVICE_UNAVAILABLE
            assert body["message"] == "数据库服务暂时不可用，请稍后重试"
            assert body["request_id"] and resp.headers["X-Request-ID"] == body["request_id"]
            for leaked in ("supersecret", "postgresql://", "Traceback", "OperationalError"):
                assert leaked not in resp.text

        feedback = client.post(
            "/api/feedback",
            json={"rating": "unresolved", "symptom": "不制冷", "diagnosis": "未知"},
            headers=headers,
        )
        assert feedback.status_code == 503
        assert feedback.json()["code"] == ErrorCode.SERVICE_UNAVAILABLE
        assert "supersecret" not in feedback.text

        admin_metrics = client.get(
            "/api/admin/business-metrics", headers={"X-Admin-Key": ADMIN_KEY}
        )
        assert admin_metrics.status_code == 503
        assert admin_metrics.json()["code"] == ErrorCode.SERVICE_UNAVAILABLE
        assert "postgresql://" not in admin_metrics.text

        # /api/health/services 同样不返回原始异常文本
        class _BrokenEngine:
            def connect(self) -> Any:
                raise OperationalError("SELECT 1", {}, Exception(secret_detail))

        from app import vectordb

        monkeypatch.setattr(app_db, "engine", _BrokenEngine())
        monkeypatch.setattr(vectordb, "health", lambda: {"ok": True, "fault_code": {"ok": True}})
        services = client.get("/api/health/services")
        assert services.status_code == 200
        sbody = services.json()
        assert sbody["ok"] is False
        assert sbody["database"]["ok"] is False
        assert sbody["database"]["error_type"] == "OperationalError"
        assert "supersecret" not in services.text and "postgresql://" not in services.text

        # readiness 503 / liveness 200
        ready = client.get("/health/ready")
        assert ready.status_code == 503
        assert ready.json()["checks"]["database"]["ok"] is False
        assert "supersecret" not in ready.text
        assert client.get("/health/live").status_code == 200
    finally:
        client.close()
        app.dependency_overrides.clear()


def test_db_outage_diagnose_main_path_without_db_still_works(
    api_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _offline_diagnose_env(monkeypatch, patch_memory=False)
    secret_detail = "connection refused postgresql://postgres:supersecret@db:5432/appliance_doctor"

    def _broken_session(*args: Any, **kwargs: Any) -> Any:
        raise OperationalError("SELECT 1", {}, Exception(secret_detail))

    # 记忆读写走 legacy SessionLocal；DB 挂时 load/save 静默降级，不拖垮诊断
    monkeypatch.setattr(app_db, "SessionLocal", _broken_session)
    headers = _guest_headers(api_client)
    response = api_client.post("/api/diagnose", json=E1_PAYLOAD, headers=headers)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "done"
    assert body["safety_level"] == "red"
    assert "supersecret" not in response.text and "OperationalError" not in response.text
