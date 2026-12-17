"""异步诊断任务服务（P1-B02：Redis Streams 持久队列 + 独立 Worker）。

- Redis 可用：任务记录写入 Redis，提交消息到 Streams，由独立 `python -m app.worker`
  消费；backend 重启/多实例共享状态，失败可重试/DLQ/协作取消。
- 无 Redis 本地降级：使用 InMemoryJobStore，并在进程内启动后台线程调用同一 Worker
  逻辑执行（只适合本地演示；进程重启任务状态不保留）。
"""
from __future__ import annotations

import threading
import time
from uuid import uuid4

from ..config import settings
from ..core.errors import AppError, ErrorCode
from ..media.images import sanitize_image_payload
from ..runtime.context import cancel_run
from ..runtime.jobs import (
    TERMINAL_STATUSES,
    InMemoryJobStore,
    JobStore,
    get_job_store,
    reset_job_store,
)
from ..runtime.worker import JobWorker
from .diagnosis import run_diagnosis

_PUBLIC_EXCLUDE = frozenset({"owner_id", "payload"})


def _public_job(job_id: str, job: dict) -> dict:
    public = {k: v for k, v in job.items() if k not in _PUBLIC_EXCLUDE}
    return {"job_id": job_id, **public}


def _run_local_job(store: JobStore, job_id: str) -> None:
    """无 Redis 降级：在后台线程里用同一 Worker 逻辑执行单个任务。"""
    worker = JobWorker(
        store,
        run_fn=lambda payload, cancel_check=None: run_diagnosis(payload, cancel_check=cancel_check),
    )
    try:
        worker.run_local_job(job_id)
    except Exception:  # noqa: BLE001 - 后台线程异常已由 worker 尽力写回状态，避免线程未捕获退出
        pass


async def submit_job(payload: dict, user_id: str) -> dict:
    """提交后台诊断任务，立即返回 job_id。payload 中的 user_id 由调用方（路由）派生。"""
    payload = sanitize_image_payload(payload)
    store = get_job_store()
    job_id = uuid4().hex[:12]
    now = time.time()
    job = {
        "job_id": job_id,
        "owner_id": user_id,
        "status": "queued",
        "created": now,
        "updated": now,
        "attempts": 0,
        "max_attempts": max(1, int(settings.job_max_attempts)),
        "payload": dict(payload),
        "result": None,
        "error": None,
        "run_id": None,
        "started_at": None,
        "finished_at": None,
        "cancel_requested": False,
        "dead_lettered": False,
        "next_attempt_at": None,
        "queue": getattr(store, "queue_name", settings.job_queue_name),
    }
    store.create_job(job)
    store.enqueue(job_id)
    if isinstance(store, InMemoryJobStore) and settings.job_local_worker_enabled:
        thread = threading.Thread(
            target=_run_local_job,
            args=(store, job_id),
            daemon=True,
            name=f"local-job-{job_id[:8]}",
        )
        thread.start()
    return {"job_id": job_id, "status": "queued", "poll": f"/api/diagnose/job/{job_id}"}


def get_job(job_id: str, user_id: str) -> dict:
    """查询后台诊断任务状态/结果；非 owner 按不存在处理（404），不存在返回旧 not_found 形状。"""
    job = get_job_store().get_job_record(job_id)
    if not job:
        return {"status": "not_found", "job_id": job_id}
    if job.get("owner_id") != user_id:
        raise AppError("任务不存在", status_code=404, code=ErrorCode.NOT_FOUND)
    return _public_job(job_id, job)


def cancel_job(job_id: str, user_id: str) -> dict:
    """取消任务（仅 owner）。

    - queued/retrying：直接置 cancelled，worker 取到消息后跳过；
    - running：写取消标记，RunContext 在下一检查点协作取消（同进程还会立即 cancel_run）；
    - cancelled：幂等返回；done/error/dead：返回 409 JOB_ALREADY_FINISHED。
    """
    store = get_job_store()
    job = store.get_job_record(job_id)
    if not job:
        raise AppError("任务不存在", status_code=404, code=ErrorCode.NOT_FOUND)
    if job.get("owner_id") != user_id:
        raise AppError("任务不存在", status_code=404, code=ErrorCode.NOT_FOUND)

    status = str(job.get("status") or "")
    if status == "cancelled":
        return _public_job(job_id, job)
    if status in TERMINAL_STATUSES:
        raise AppError(
            "任务已结束，无法取消",
            status_code=409,
            code=ErrorCode.JOB_ALREADY_FINISHED,
            details={"job_id": job_id, "status": status},
        )

    now = time.time()
    job["cancel_requested"] = True
    job["updated"] = now
    store.request_cancel(job_id)
    if status in ("queued", "retrying"):
        job.update(status="cancelled", finished_at=now, error="任务已取消")
        store.save_job(job)
    else:
        store.save_job(job)
        run_id = job.get("run_id")
        if run_id:
            cancel_run(str(run_id))
    return _public_job(job_id, job)


def reset_jobs_state() -> None:
    """测试隔离：清除全局 store 引用（不清 Redis 数据）。"""
    reset_job_store()
