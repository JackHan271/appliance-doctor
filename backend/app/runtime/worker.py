# -*- coding: utf-8 -*-
"""持久异步诊断 Worker（P1-B02）。

任务状态机：
    queued ──▶ running ──▶ done
                  │
                  ├─ 瞬态错误且 attempts < max_attempts ──▶ retrying ──(到期重新入队)──▶ running
                  ├─ 瞬态错误耗尽 / 非瞬态错误 ──▶ error + DLQ（dead_lettered=True）
                  └─ 收到取消（API 标记 / run_id 取消）──▶ cancelled

恢复语义：
- Worker 处理消息后显式 XACK；若 Worker 崩溃，消息留在 Pending 列表；
  超过 `JOB_VISIBILITY_TIMEOUT_MS` 后由 `XAUTOCLAIM` 重新领取并再次执行（至少一次），
  因此任务副作用必须幂等；诊断结果写入本身是覆盖式写回，天然幂等。
- Redis 持久化任务记录，backend / worker 重启后仍可查询状态与结果。
- 无 Redis 的本地降级模式由 services.jobs 启动进程内线程调用同一 Worker 逻辑。
"""
from __future__ import annotations

import logging
import time
from collections.abc import Callable
from typing import Any

from ..config import settings
from ..core.errors import AppError, ErrorCode
from .jobs import TERMINAL_STATUSES, JobStore, RedisJobStore, now_ts
from .resilience import is_transient_error

logger = logging.getLogger("app.runtime.worker")


def summarize_error(exc: BaseException, limit: int = 300) -> str:
    message = " ".join(str(exc).split())
    if len(message) > limit:
        message = message[:limit] + "…"
    return f"{type(exc).__name__}: {message}" if message else type(exc).__name__


class JobWorker:
    """单个 Worker（可配置消费组/消费名/重试策略/可见性超时）。"""

    def __init__(
        self,
        store: JobStore,
        *,
        run_fn: Callable[..., dict[str, Any]] | None = None,
        consumer_name: str | None = None,
        queue_name: str | None = None,
        max_attempts: int | None = None,
        retry_backoff_seconds: float | None = None,
        visibility_timeout_ms: int | None = None,
        poll_block_ms: int | None = None,
        reclaim_interval_seconds: float | None = None,
    ) -> None:
        self.store = store
        self._run_fn = run_fn
        self.queue_name = queue_name or getattr(store, "queue_name", None) or settings.job_queue_name or "diagnose"
        self.consumer_name = (consumer_name or settings.job_consumer_name or "").strip()
        if not self.consumer_name:
            import os
            import socket

            self.consumer_name = f"worker-{socket.gethostname()}-{os.getpid()}"
        self.max_attempts = max(1, int(settings.job_max_attempts if max_attempts is None else max_attempts))
        self.retry_backoff_seconds = max(
            0.0,
            float(settings.job_retry_backoff_seconds if retry_backoff_seconds is None else retry_backoff_seconds),
        )
        self.visibility_timeout_ms = max(
            0,
            int(settings.job_visibility_timeout_ms if visibility_timeout_ms is None else visibility_timeout_ms),
        )
        self.poll_block_ms = max(
            0,
            int(settings.job_poll_block_ms if poll_block_ms is None else poll_block_ms),
        )
        self.reclaim_interval_seconds = max(
            0.0,
            float(
                settings.job_reclaim_interval_seconds
                if reclaim_interval_seconds is None
                else reclaim_interval_seconds
            ),
        )
        self._last_reclaim = float("-inf")
        self.processed_count = 0

    # ---------------------------------------------------------------- run_fn 与取消
    def _resolve_run_fn(self) -> Callable[..., dict[str, Any]]:
        if self._run_fn is not None:
            return self._run_fn
        # 延迟导入，避免 runtime 包反向依赖 services 造成循环导入
        from ..services.diagnosis import run_diagnosis

        return run_diagnosis

    def _is_cancel_requested(self, job_id: str) -> bool:
        try:
            return bool(self.store.is_cancel_requested(job_id))
        except Exception:  # noqa: BLE001 - 存储抖动不应误取消
            return False

    def _finish(self, job: dict[str, Any], **updates: Any) -> dict[str, Any]:
        now = now_ts()
        job.update(updated=now, **updates)
        if job.get("status") in TERMINAL_STATUSES and job.get("finished_at") is None:
            job["finished_at"] = now
            job["updated"] = now
        self.store.save_job(job)
        return job

    def _mark_cancelled(self, job: dict[str, Any]) -> dict[str, Any]:
        return self._finish(
            job,
            status="cancelled",
            error=job.get("error") or "任务已取消",
            cancel_requested=True,
        )

    def _handle_failure(
        self,
        job: dict[str, Any],
        exc: BaseException,
        *,
        attempts: int,
        message_id: str | None,
    ) -> dict[str, Any]:
        job_id = str(job["job_id"])
        if isinstance(exc, AppError) and exc.code == ErrorCode.RUN_CANCELLED:
            result = self._mark_cancelled(job)
            self._safe_ack(message_id)
            return result
        if self._is_cancel_requested(job_id):
            result = self._mark_cancelled(job)
            self._safe_ack(message_id)
            return result

        transient = is_transient_error(exc)
        max_attempts = max(1, int(self.max_attempts))
        error_text = summarize_error(exc)

        if transient and attempts < max_attempts:
            delay = self.retry_backoff_seconds * (2 ** max(0, attempts - 1))
            next_attempt_at = now_ts() + delay
            job.update(
                status="retrying",
                error=error_text,
                attempts=attempts,
                next_attempt_at=next_attempt_at,
                updated=now_ts(),
            )
            self.store.save_job(job)
            self.store.schedule_retry(job_id, next_attempt_at)
            self._safe_ack(message_id)
            logger.warning(
                "job.retry_scheduled job_id=%s attempt=%s/%s delay=%.2fs error=%s",
                job_id,
                attempts,
                max_attempts,
                delay,
                error_text,
            )
            return job

        reason = "max_attempts_exhausted" if transient else "non_transient_error"
        result = self._finish(
            job,
            status="error",
            error=error_text,
            attempts=attempts,
            dead_lettered=True,
            next_attempt_at=None,
        )
        dead_at = now_ts()
        try:
            self.store.push_dlq(
                {
                    "job_id": job_id,
                    "error": error_text,
                    "attempts": attempts,
                    "dead_at": dead_at,
                    "reason": reason,
                    "status": "error",
                }
            )
        except Exception:  # noqa: BLE001 - DLQ 写入失败不应掩盖任务错误状态
            logger.exception("job.dlq_push_failed job_id=%s", job_id)
        self._safe_ack(message_id)
        logger.error(
            "job.failed job_id=%s attempts=%s reason=%s error=%s",
            job_id,
            attempts,
            reason,
            error_text,
        )
        return result

    def _safe_ack(self, message_id: str | None) -> None:
        if not message_id:
            return
        try:
            self.store.ack(message_id)
        except Exception:  # noqa: BLE001 - ACK 失败留给 reclaim 再次处理（任务记录已是终态/重试态幂等）
            logger.exception("job.ack_failed message_id=%s", message_id)

    # ---------------------------------------------------------------- 核心处理
    def process_job(self, job_id: str, message_id: str | None = None) -> dict[str, Any] | None:
        """处理一个任务；返回更新后的任务记录（不存在返回 None）。"""
        job = self.store.get_job_record(job_id)
        if job is None:
            self._safe_ack(message_id)
            return None

        status = str(job.get("status") or "")
        if status in TERMINAL_STATUSES:
            self._safe_ack(message_id)
            return job
        if status == "cancelled" or self._is_cancel_requested(job_id) or job.get("cancel_requested"):
            result = self._mark_cancelled(job)
            self._safe_ack(message_id)
            return result

        attempts = int(job.get("attempts") or 0) + 1
        now = now_ts()
        job.update(
            status="running",
            attempts=attempts,
            max_attempts=self.max_attempts,
            started_at=job.get("started_at") or now,
            updated=now,
            error=None,
            next_attempt_at=None,
        )
        self.store.save_job(job)

        payload = dict(job.get("payload") or {})
        run_fn = self._resolve_run_fn()
        cancel_check = lambda: self._is_cancel_requested(job_id)  # noqa: E731

        try:
            result = run_fn(payload, cancel_check=cancel_check)
        except BaseException as exc:  # noqa: BLE001 - 包含 AppError 与外部异常，统一做重试/终态判断
            if isinstance(exc, (KeyboardInterrupt, SystemExit)):
                raise
            return self._handle_failure(job, exc, attempts=attempts, message_id=message_id)

        run_id = result.get("run_id") if isinstance(result, dict) else None
        job.update(
            status="done",
            result=result,
            error=None,
            run_id=run_id or job.get("run_id"),
            finished_at=now_ts(),
            updated=now_ts(),
        )
        self.store.save_job(job)
        self._safe_ack(message_id)
        self.processed_count += 1
        return job

    def _reclaim_if_due(self) -> list[tuple[str, str]]:
        now = time.monotonic()
        if now - self._last_reclaim < self.reclaim_interval_seconds:
            return []
        self._last_reclaim = now
        if not isinstance(self.store, RedisJobStore):
            return []
        try:
            return self.store.reclaim(
                self.consumer_name,
                self.visibility_timeout_ms,
                count=10,
            )
        except Exception:  # noqa: BLE001 - reclaim 失败不阻塞新任务消费
            logger.exception("job.reclaim_failed")
            return []

    def run_once(self, block_ms: int | None = None, *, reclaim: bool = True) -> bool:
        """执行一次消费循环：先处理到期的重试/待接管消息，再读取一条新消息。"""
        try:
            self.store.promote_due_retries()
        except Exception:  # noqa: BLE001
            logger.exception("job.promote_retries_failed")

        if reclaim:
            reclaimed = self._reclaim_if_due()
            if reclaimed:
                for message_id, job_id in reclaimed:
                    self.process_job(job_id, message_id)
                return True

        wait_ms = self.poll_block_ms if block_ms is None else block_ms
        messages = self.store.dequeue(self.consumer_name, wait_ms, count=1)
        if not messages:
            return False
        for message_id, job_id in messages:
            self.process_job(job_id, message_id)
        return True

    def run_forever(self, stop_event: Any | None = None) -> None:
        """循环消费直到 stop_event 置位或收到 KeyboardInterrupt；优雅退出。"""
        idle_sleep = min(0.5, max(0.05, self.poll_block_ms / 1000.0)) if self.poll_block_ms else 0.1
        while stop_event is None or not stop_event.is_set():
            try:
                handled = self.run_once()
            except KeyboardInterrupt:
                break
            except Exception:  # noqa: BLE001 - worker 常驻，不应因单次异常退出
                logger.exception("worker.loop_error")
                handled = False
            if not handled:
                if stop_event is not None:
                    stop_event.wait(idle_sleep)
                else:
                    time.sleep(idle_sleep)

    def run_local_job(self, job_id: str) -> dict[str, Any] | None:
        """本地降级模式：在进程内线程里执行一个任务，必要时等待重试退避。"""
        while True:
            job = self.process_job(job_id)
            if job is None or job.get("status") in TERMINAL_STATUSES:
                return job
            if job.get("status") == "retrying":
                due = float(job.get("next_attempt_at") or 0.0)
                delay = max(0.0, due - time.time())
                if delay > 0:
                    time.sleep(min(delay, 30.0))
                continue
            return job
