# -*- coding: utf-8 -*-
"""P1-B02 持久异步任务与 Worker 离线测试。

覆盖：
- InMemoryJobStore + JobWorker：提交/执行/done/owner 隔离；
- 瞬态失败重试成功、重试耗尽入 DLQ、非瞬态不重试；
- queued / running 取消（协作取消通过 cancel_check 生效）；
- Redis Streams + fakeredis：持久化、重启后新 store 读取、XAUTOCLAIM 接管、重试 zset、DLQ、前缀隔离；
- API：submit / poll / cancel / 幂等键不重复建任务 / 非 owner 404；
- CLI 入口与无 Redis 报错。
"""
from __future__ import annotations

import asyncio
import threading
import time
from collections.abc import Generator
from typing import Any

import fakeredis
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from app.api.deps import get_db
from app.config import settings
from app.core.errors import AppError, ErrorCode
from app.db import Base
from app.main import create_app
from app.runtime.context import RunContext
from app.runtime.jobs import (
    InMemoryJobStore,
    RedisJobStore,
    get_job_store,
    set_job_store,
)
from app.runtime.worker import JobWorker
from app.services import jobs as jobs_service
from app.worker import build_parser
from app.worker import main as worker_main

JWT_SECRET = "test-secret-key-at-least-32-bytes-long"


# ---------------------------------------------------------------- helpers


def _make_job(job_id: str, *, owner: str = "u1", payload: dict | None = None, **extra: Any) -> dict:
    now = time.time()
    job = {
        "job_id": job_id,
        "owner_id": owner,
        "status": "queued",
        "created": now,
        "updated": now,
        "attempts": 0,
        "max_attempts": 3,
        "payload": payload or {"brand": "海尔", "symptom": "不制冷", "user_id": owner},
        "result": None,
        "error": None,
        "run_id": None,
        "started_at": None,
        "finished_at": None,
        "cancel_requested": False,
        "dead_lettered": False,
        "next_attempt_at": None,
    }
    job.update(extra)
    return job


def _ok_run(payload: dict, cancel_check=None) -> dict:
    del cancel_check
    return {
        "status": "done",
        "thread_id": "thread-1",
        "run_id": "run-1",
        "diagnosis": f"ok:{payload.get('symptom', '')}",
        "safety_level": "green",
    }


def _seed_submit(store: InMemoryJobStore, monkeypatch: pytest.MonkeyPatch, job_id: str = "job-1") -> dict:
    """直接通过 store 建一个 queued 任务（不走 API/本地线程，由测试手动驱动 Worker）。"""
    set_job_store(store)
    monkeypatch.setattr(settings, "job_local_worker_enabled", False)
    job = _make_job(job_id)
    store.create_job(job)
    store.enqueue(job_id)
    return job


# ---------------------------------------------------------------- InMemory + Worker


def test_worker_success_public_view_and_owner_isolation(monkeypatch: pytest.MonkeyPatch) -> None:
    store = InMemoryJobStore()
    set_job_store(store)
    monkeypatch.setattr(settings, "job_local_worker_enabled", False)
    submitted = asyncio.run(jobs_service.submit_job({"brand": "海尔", "symptom": "不制冷"}, "u1"))
    job_id = submitted["job_id"]
    assert submitted["status"] == "queued"
    assert submitted["poll"] == f"/api/diagnose/job/{job_id}"

    worker = JobWorker(store, run_fn=_ok_run, consumer_name="c-test")
    assert worker.run_once() is True
    job = jobs_service.get_job(job_id, "u1")
    assert job["job_id"] == job_id
    assert job["status"] == "done"
    assert job["attempts"] == 1
    assert job["result"]["status"] == "done"
    assert job["result"]["run_id"] == "run-1"
    assert job["run_id"] == "run-1"
    assert job["finished_at"] is not None
    assert "owner_id" not in job and "payload" not in job

    with pytest.raises(AppError) as exc:
        jobs_service.get_job(job_id, "u2")
    assert exc.value.status_code == 404
    assert jobs_service.get_job("missing", "u1") == {"status": "not_found", "job_id": "missing"}


def test_transient_retry_then_success(monkeypatch: pytest.MonkeyPatch) -> None:
    store = InMemoryJobStore()
    job = _seed_submit(store, monkeypatch)
    job_id = job["job_id"]
    calls = {"n": 0}

    def flaky(payload: dict, cancel_check=None) -> dict:
        del payload, cancel_check
        calls["n"] += 1
        if calls["n"] == 1:
            raise TimeoutError("temporary timeout")
        return {"status": "done", "run_id": "run-2", "diagnosis": "ok", "safety_level": "green"}

    worker = JobWorker(store, run_fn=flaky, max_attempts=3, retry_backoff_seconds=0.0, consumer_name="c1")
    assert worker.run_once() is True
    after_first = store.get_job_record(job_id)
    assert after_first is not None
    assert after_first["status"] == "retrying"
    assert after_first["attempts"] == 1
    assert "TimeoutError" in after_first["error"]
    assert calls["n"] == 1

    assert worker.run_once() is True
    final = store.get_job_record(job_id)
    assert final is not None
    assert final["status"] == "done"
    assert final["attempts"] == 2
    assert calls["n"] == 2
    assert store.list_dlq() == []


def test_retry_exhausted_enters_dlq(monkeypatch: pytest.MonkeyPatch) -> None:
    store = InMemoryJobStore()
    job = _seed_submit(store, monkeypatch)
    job_id = job["job_id"]

    def always_timeout(payload: dict, cancel_check=None) -> dict:
        del payload, cancel_check
        raise TimeoutError("still down")

    worker = JobWorker(store, run_fn=always_timeout, max_attempts=2, retry_backoff_seconds=0.0, consumer_name="c1")
    assert worker.run_once() is True  # attempt 1 -> retrying
    assert worker.run_once() is True  # attempt 2 -> error + DLQ
    final = store.get_job_record(job_id)
    assert final is not None
    assert final["status"] == "error"
    assert final["attempts"] == 2
    assert final["dead_lettered"] is True
    assert "TimeoutError" in final["error"]
    dlq = store.list_dlq()
    assert len(dlq) == 1
    assert dlq[0]["job_id"] == job_id
    assert dlq[0]["reason"] == "max_attempts_exhausted"
    assert dlq[0]["attempts"] == 2
    # 终态任务不再执行
    assert worker.run_once() is False


def test_non_transient_error_not_retried_and_goes_dlq(monkeypatch: pytest.MonkeyPatch) -> None:
    store = InMemoryJobStore()
    job = _seed_submit(store, monkeypatch)
    job_id = job["job_id"]
    calls = {"n": 0}

    def bad_request(payload: dict, cancel_check=None) -> dict:
        del payload, cancel_check
        calls["n"] += 1
        raise ValueError("invalid input")

    worker = JobWorker(store, run_fn=bad_request, max_attempts=3, retry_backoff_seconds=0.0, consumer_name="c1")
    assert worker.run_once() is True
    final = store.get_job_record(job_id)
    assert final is not None
    assert final["status"] == "error"
    assert final["attempts"] == 1
    assert calls["n"] == 1
    dlq = store.list_dlq()
    assert len(dlq) == 1
    assert dlq[0]["reason"] == "non_transient_error"
    assert worker.run_once() is False


def test_cancel_queued_job_is_skipped_by_worker(monkeypatch: pytest.MonkeyPatch) -> None:
    store = InMemoryJobStore()
    job = _seed_submit(store, monkeypatch)
    job_id = job["job_id"]
    calls = {"n": 0}

    def should_not_run(payload: dict, cancel_check=None) -> dict:
        del cancel_check
        calls["n"] += 1
        return _ok_run(payload)

    cancelled = jobs_service.cancel_job(job_id, "u1")
    assert cancelled["status"] == "cancelled"
    assert cancelled["cancel_requested"] is True
    assert store.is_cancel_requested(job_id) is True

    worker = JobWorker(store, run_fn=should_not_run, consumer_name="c1")
    worker.run_once()
    assert calls["n"] == 0
    final = store.get_job_record(job_id)
    assert final is not None
    assert final["status"] == "cancelled"
    # 幂等取消
    again = jobs_service.cancel_job(job_id, "u1")
    assert again["status"] == "cancelled"


def test_cancel_running_job_cooperatively_via_cancel_check(monkeypatch: pytest.MonkeyPatch) -> None:
    store = InMemoryJobStore()
    _seed_submit(store, monkeypatch, job_id="job-running")
    store.save_job(
        {
            **_make_job("job-running"),
            "status": "queued",
        }
    )
    started = threading.Event()
    saw_cancel = threading.Event()

    def long_run(payload: dict, cancel_check=None) -> dict:
        del payload
        started.set()
        for _ in range(200):
            if cancel_check is not None and cancel_check():
                saw_cancel.set()
                raise AppError("运行已取消", status_code=409, code=ErrorCode.RUN_CANCELLED)
            time.sleep(0.01)
        return _ok_run({"symptom": "late"})

    worker = JobWorker(store, run_fn=long_run, consumer_name="c1")
    thread = threading.Thread(target=worker.run_once, daemon=True)
    thread.start()
    assert started.wait(timeout=2.0)

    result = jobs_service.cancel_job("job-running", "u1")
    assert result["status"] == "running"
    assert result["cancel_requested"] is True
    thread.join(timeout=3.0)
    assert not thread.is_alive()
    assert saw_cancel.wait(timeout=1.0)

    final = store.get_job_record("job-running")
    assert final is not None
    assert final["status"] == "cancelled"
    assert final["cancel_requested"] is True
    assert final["finished_at"] is not None


def test_cancel_finished_job_conflict_and_non_owner(monkeypatch: pytest.MonkeyPatch) -> None:
    store = InMemoryJobStore()
    set_job_store(store)
    store.create_job(_make_job("job-done", owner="u1", status="done", result={"status": "done"}))
    with pytest.raises(AppError) as exc:
        jobs_service.cancel_job("job-done", "u1")
    assert exc.value.status_code == 409
    assert exc.value.code == ErrorCode.JOB_ALREADY_FINISHED

    with pytest.raises(AppError) as exc2:
        jobs_service.cancel_job("job-done", "u2")
    assert exc2.value.status_code == 404

    with pytest.raises(AppError) as exc3:
        jobs_service.cancel_job("missing", "u1")
    assert exc3.value.status_code == 404


def test_run_context_cancel_check_callback() -> None:
    flag = {"cancel": False}
    ctx = RunContext(cancel_check=lambda: flag["cancel"], timeout_seconds=0)
    ctx.check_ready()
    flag["cancel"] = True
    assert ctx.cancelled is True
    with pytest.raises(AppError) as exc:
        ctx.check_ready()
    assert exc.value.code == ErrorCode.RUN_CANCELLED


# ---------------------------------------------------------------- Redis Streams (fakeredis)


def _fake_redis() -> Any:
    return fakeredis.FakeRedis(decode_responses=True)


def test_redis_streams_persist_restart_and_consume() -> None:
    fake = _fake_redis()
    fake.set("checkpoint:thread-keep", "keep-me")
    store1 = RedisJobStore(fake, queue_name="testq", group_name="g-test", ttl_seconds=60)
    job = _make_job("rj-1")
    store1.create_job(job)
    store1.enqueue("rj-1")

    # 模拟 backend/worker 重启：新 store 实例读取同一 Redis
    store2 = RedisJobStore(fake, queue_name="testq", group_name="g-test", ttl_seconds=60)
    assert store2.get_job_record("rj-1") is not None
    worker = JobWorker(store2, run_fn=_ok_run, consumer_name="c1", queue_name="testq")
    assert worker.run_once(reclaim=False) is True
    restarted = RedisJobStore(fake, queue_name="testq", group_name="g-test")
    final = restarted.get_job_record("rj-1")
    assert final is not None
    assert final["status"] == "done"
    assert final["result"]["run_id"] == "run-1"
    assert fake.get("checkpoint:thread-keep") == "keep-me"
    # 键前缀隔离：只出现 job: 命名空间，不触碰 checkpoint
    assert all(k.startswith("job:") or k == "checkpoint:thread-keep" for k in fake.keys())


def test_redis_streams_reclaim_pending_after_worker_crash() -> None:
    fake = _fake_redis()
    store = RedisJobStore(fake, queue_name="reclaimq", group_name="g-reclaim", ttl_seconds=60)
    store.create_job(_make_job("rj-pending"))
    store.enqueue("rj-pending")
    # 模拟一个 worker 取走消息后崩溃（未 ACK）
    raw = fake.xreadgroup("g-reclaim", "dead-worker", {store.stream_key: ">"}, count=1)
    assert raw and raw[0][1]
    pending = fake.xpending(store.stream_key, "g-reclaim")
    assert pending["pending"] == 1

    rescuer_store = RedisJobStore(fake, queue_name="reclaimq", group_name="g-reclaim", ttl_seconds=60)
    rescuer = JobWorker(
        rescuer_store,
        run_fn=_ok_run,
        consumer_name="rescuer",
        queue_name="reclaimq",
        visibility_timeout_ms=0,
        reclaim_interval_seconds=0.0,
    )
    assert rescuer.run_once(reclaim=True) is True
    final = rescuer_store.get_job_record("rj-pending")
    assert final is not None
    assert final["status"] == "done"
    assert rescuer_store.list_dlq() == []


def test_redis_retry_zset_and_dlq() -> None:
    fake = _fake_redis()
    store = RedisJobStore(fake, queue_name="retryq", group_name="g-retry", ttl_seconds=60)
    store.create_job(_make_job("rj-retry"))
    store.enqueue("rj-retry")
    calls = {"n": 0}

    def flaky(payload: dict, cancel_check=None) -> dict:
        del payload, cancel_check
        calls["n"] += 1
        if calls["n"] == 1:
            raise ConnectionError("redis-like transient")
        return {"status": "done", "run_id": "run-retry", "diagnosis": "ok", "safety_level": "green"}

    worker = JobWorker(
        store,
        run_fn=flaky,
        consumer_name="c1",
        queue_name="retryq",
        max_attempts=3,
        retry_backoff_seconds=0.0,
        reclaim_interval_seconds=9999.0,
    )
    assert worker.run_once(reclaim=False) is True
    mid = store.get_job_record("rj-retry")
    assert mid is not None and mid["status"] == "retrying"
    assert fake.zcard(store.retry_key) == 1
    assert worker.run_once(reclaim=False) is True  # promote_due_retries + 消费
    final = store.get_job_record("rj-retry")
    assert final is not None and final["status"] == "done"
    assert final["attempts"] == 2

    # 重试耗尽 -> error + DLQ 流
    store.create_job(_make_job("rj-dead"))
    store.enqueue("rj-dead")

    def always_timeout(payload: dict, cancel_check=None) -> dict:
        del payload, cancel_check
        raise TimeoutError("down")

    dead_worker = JobWorker(
        store,
        run_fn=always_timeout,
        consumer_name="c2",
        queue_name="retryq",
        max_attempts=1,
        retry_backoff_seconds=0.0,
        reclaim_interval_seconds=9999.0,
    )
    assert dead_worker.run_once(reclaim=False) is True
    dead = store.get_job_record("rj-dead")
    assert dead is not None
    assert dead["status"] == "error"
    assert dead["dead_lettered"] is True
    dlq = store.list_dlq()
    assert len(dlq) == 1
    assert dlq[0]["job_id"] == "rj-dead"
    assert dlq[0]["reason"] == "max_attempts_exhausted"


def test_redis_cancel_flag_and_promote_cancelled_retry() -> None:
    fake = _fake_redis()
    store = RedisJobStore(fake, queue_name="cancelq", group_name="g-cancel", ttl_seconds=60)
    store.create_job(_make_job("rj-c1"))
    store.enqueue("rj-c1")
    # 取一条消息进入 pending，同时标记取消；随后下一次运行前应被标记 cancelled 而非执行
    fake.xreadgroup("g-cancel", "w1", {store.stream_key: ">"}, count=1)
    store.create_job(
        {
            **_make_job("rj-c2"),
            "status": "retrying",
            "cancel_requested": True,
        }
    )
    store.request_cancel("rj-c2")
    store.schedule_retry("rj-c2", 0)
    assert store.is_cancel_requested("rj-c2") is True
    promoted = store.promote_due_retries(now=time.time() + 10)
    assert promoted == 0
    final = store.get_job_record("rj-c2")
    assert final is not None and final["status"] == "cancelled"
    # checkpoint 键不被触碰
    fake.set("checkpoint:thread-x", "keep")
    store.request_cancel("rj-c1")
    assert fake.get("checkpoint:thread-x") == "keep"


# ---------------------------------------------------------------- API 集成


@pytest.fixture
def api_client(monkeypatch: pytest.MonkeyPatch) -> Generator[TestClient, None, None]:
    monkeypatch.setattr(settings, "jwt_secret", JWT_SECRET)
    monkeypatch.setattr(settings, "rate_limit_per_minute", 0)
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


def test_api_submit_poll_cancel_and_ownership(
    api_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "job_local_worker_enabled", False)
    headers_a = _guest_headers(api_client)
    headers_b = _guest_headers(api_client)
    payload = {"brand": "海尔", "symptom": "不制冷"}

    submitted = api_client.post("/api/diagnose/submit", json=payload, headers=headers_a)
    assert submitted.status_code == 200
    body = submitted.json()
    job_id = body["job_id"]
    assert body["status"] == "queued"
    assert body["poll"] == f"/api/diagnose/job/{job_id}"

    own = api_client.get(f"/api/diagnose/job/{job_id}", headers=headers_a)
    assert own.status_code == 200
    assert own.json()["status"] == "queued"
    assert "owner_id" not in own.json() and "payload" not in own.json()

    other = api_client.get(f"/api/diagnose/job/{job_id}", headers=headers_b)
    assert other.status_code == 404
    assert other.json()["code"] == ErrorCode.NOT_FOUND

    other_cancel = api_client.post(f"/api/diagnose/job/{job_id}/cancel", headers=headers_b)
    assert other_cancel.status_code == 404

    cancelled = api_client.post(f"/api/diagnose/job/{job_id}/cancel", headers=headers_a)
    assert cancelled.status_code == 200
    assert cancelled.json()["status"] == "cancelled"
    polled = api_client.get(f"/api/diagnose/job/{job_id}", headers=headers_a)
    assert polled.json()["status"] == "cancelled"

    missing_cancel = api_client.post("/api/diagnose/job/missing/cancel", headers=headers_a)
    assert missing_cancel.status_code == 404
    assert missing_cancel.json()["code"] == ErrorCode.NOT_FOUND
    assert "/api/diagnose/job/{job_id}/cancel" in api_client.get("/openapi.json").json()["paths"]


def test_api_submit_local_worker_done_and_idempotency(
    api_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "job_local_worker_enabled", True)
    monkeypatch.setattr(
        jobs_service,
        "run_diagnosis",
        lambda payload, cancel_check=None: {
            "status": "done",
            "thread_id": "thread-local",
            "run_id": "run-local",
            "diagnosis": "ok",
            "safety_level": "green",
            "hypotheses": [],
        },
    )
    headers = {**_guest_headers(api_client), "Idempotency-Key": "job-idem-1"}
    payload = {"brand": "海尔", "symptom": "门封条不严"}

    first = api_client.post("/api/diagnose/submit", json=payload, headers=headers)
    second = api_client.post("/api/diagnose/submit", json=payload, headers=headers)
    assert first.status_code == 200 and second.status_code == 200
    assert first.json()["job_id"] == second.json()["job_id"]
    job_id = first.json()["job_id"]
    store = get_job_store()
    assert isinstance(store, InMemoryJobStore)
    assert len(store._jobs) == 1

    deadline = time.time() + 3.0
    status_body: dict[str, Any] = {}
    poll_headers = {"Authorization": headers["Authorization"]}
    while time.time() < deadline:
        response = api_client.get(f"/api/diagnose/job/{job_id}", headers=poll_headers)
        assert response.status_code == 200
        status_body = response.json()
        if status_body["status"] in ("done", "error", "cancelled"):
            break
        time.sleep(0.02)
    assert status_body["status"] == "done"
    assert status_body["result"]["diagnosis"] == "ok"
    assert status_body["run_id"] == "run-local"

    finished_cancel = api_client.post(f"/api/diagnose/job/{job_id}/cancel", headers=poll_headers)
    assert finished_cancel.status_code == 409
    assert finished_cancel.json()["code"] == ErrorCode.JOB_ALREADY_FINISHED


def test_worker_cli_help_and_no_redis(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    parser = build_parser()
    help_text = parser.format_help()
    assert "Redis Streams" in help_text and "--once" in help_text

    monkeypatch.setattr(settings, "redis_url", "")
    assert worker_main([]) == 2
    captured = capsys.readouterr()
    assert "REDIS_URL" in captured.err

    with pytest.raises(SystemExit) as exc:
        worker_main(["--help"])
    assert exc.value.code == 0
