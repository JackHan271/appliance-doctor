# -*- coding: utf-8 -*-
"""持久异步任务存储与 Redis Streams 队列（P1-B02）。

选型：**Redis Streams + consumer group + 独立 Worker**（纯 Python `redis`），不引入
Celery/Arq：
- Redis 已在部署中（缓存/checkpoint/幂等/限流），零新增外部服务；
- Streams 天然支持消息确认（XACK）、消费组、Pending 列表与 XAUTOCLAIM 故障接管，
  适合本项目的“提交即返回 + 轮询结果 + 失败重试/DLQ + 重启恢复”模型；
- 纯 Python 跨 Windows/Linux，本地无 Redis 时用 InMemoryJobStore + 进程内线程降级。

Redis 键命名空间（与 `cache:`、RedisSaver checkpoint、`idem:`、`ratelimit:` 完全隔离，
任何清理都不使用 FLUSHDB）：
- `job:{job_id}`                 任务记录 JSON（含 owner_id / payload / status / result / error）
- `job:stream:{queue}`           待消费消息流
- `job:group:{queue}`            消费组名（由配置 `JOB_CONSUMER_GROUP` 直接指定）
- `job:retry:{queue}`            延迟重试有序集合（score=下次可执行时间戳）
- `job:dlq:{queue}`              死信流（超过最大尝试次数或非瞬态失败的任务）
- `job:cancel:{job_id}`          取消标记（跨进程协作取消，TTL 跟随任务 TTL）
"""
from __future__ import annotations

import copy
import json
import threading
import time
from collections import deque
from typing import Any

from ..config import settings

JOB_PREFIX = "job:"
JOB_CANCEL_PREFIX = "job:cancel:"
JOB_STREAM_PREFIX = "job:stream:"
JOB_RETRY_PREFIX = "job:retry:"
JOB_DLQ_PREFIX = "job:dlq:"

TERMINAL_STATUSES = frozenset({"done", "error", "cancelled", "dead"})


def now_ts() -> float:
    return time.time()


def job_record_key(job_id: str) -> str:
    return f"{JOB_PREFIX}{job_id}"


def job_cancel_key(job_id: str) -> str:
    return f"{JOB_CANCEL_PREFIX}{job_id}"


def job_stream_key(queue: str) -> str:
    return f"{JOB_STREAM_PREFIX}{queue}"


def job_retry_key(queue: str) -> str:
    return f"{JOB_RETRY_PREFIX}{queue}"


def job_dlq_key(queue: str) -> str:
    return f"{JOB_DLQ_PREFIX}{queue}"


class JobStore:
    """任务存储 + 队列抽象。"""

    backend = "base"
    persistent = False

    def create_job(self, job: dict[str, Any]) -> None:  # pragma: no cover - 接口
        raise NotImplementedError

    def get_job_record(self, job_id: str) -> dict[str, Any] | None:  # pragma: no cover
        raise NotImplementedError

    def save_job(self, job: dict[str, Any]) -> None:  # pragma: no cover
        raise NotImplementedError

    def delete_job(self, job_id: str) -> None:  # pragma: no cover
        raise NotImplementedError

    def enqueue(self, job_id: str) -> None:  # pragma: no cover
        raise NotImplementedError

    def dequeue(self, consumer: str, block_ms: int, count: int = 1) -> list[tuple[str, str]]:  # pragma: no cover
        raise NotImplementedError

    def ack(self, message_id: str) -> None:  # pragma: no cover
        raise NotImplementedError

    def reclaim(self, consumer: str, min_idle_ms: int, count: int = 10) -> list[tuple[str, str]]:  # pragma: no cover
        raise NotImplementedError

    def schedule_retry(self, job_id: str, due_at: float) -> None:  # pragma: no cover
        raise NotImplementedError

    def promote_due_retries(self, now: float | None = None) -> int:  # pragma: no cover
        raise NotImplementedError

    def request_cancel(self, job_id: str) -> None:  # pragma: no cover
        raise NotImplementedError

    def is_cancel_requested(self, job_id: str) -> bool:  # pragma: no cover
        raise NotImplementedError

    def push_dlq(self, record: dict[str, Any]) -> None:  # pragma: no cover
        raise NotImplementedError

    def list_dlq(self, limit: int = 50) -> list[dict[str, Any]]:  # pragma: no cover
        raise NotImplementedError


class InMemoryJobStore(JobStore):
    """本地降级/单测用：内存任务记录 + 进程内队列（不跨进程/重启持久化）。"""

    backend = "memory"
    persistent = False

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._jobs: dict[str, dict[str, Any]] = {}
        self._queue: deque[tuple[str, str]] = deque()
        self._retry: dict[str, float] = {}
        self._cancel: set[str] = set()
        self._dlq: list[dict[str, Any]] = []
        self._seq = 0

    def create_job(self, job: dict[str, Any]) -> None:
        with self._lock:
            self._jobs[str(job["job_id"])] = copy.deepcopy(job)

    def get_job_record(self, job_id: str) -> dict[str, Any] | None:
        with self._lock:
            job = self._jobs.get(job_id)
            return copy.deepcopy(job) if job is not None else None

    def save_job(self, job: dict[str, Any]) -> None:
        with self._lock:
            self._jobs[str(job["job_id"])] = copy.deepcopy(job)

    def delete_job(self, job_id: str) -> None:
        with self._lock:
            self._jobs.pop(job_id, None)
            self._cancel.discard(job_id)
            self._retry.pop(job_id, None)

    def enqueue(self, job_id: str) -> None:
        with self._lock:
            self._seq += 1
            self._queue.append((f"mem-{self._seq}-0", job_id))

    def dequeue(self, consumer: str, block_ms: int, count: int = 1) -> list[tuple[str, str]]:
        del consumer, block_ms
        with self._lock:
            out: list[tuple[str, str]] = []
            while self._queue and len(out) < max(1, count):
                out.append(self._queue.popleft())
            return out

    def ack(self, message_id: str) -> None:
        del message_id

    def reclaim(self, consumer: str, min_idle_ms: int, count: int = 10) -> list[tuple[str, str]]:
        del consumer, min_idle_ms, count
        return []

    def schedule_retry(self, job_id: str, due_at: float) -> None:
        with self._lock:
            self._retry[job_id] = float(due_at)

    def promote_due_retries(self, now: float | None = None) -> int:
        current = now_ts() if now is None else now
        with self._lock:
            due = [jid for jid, at in self._retry.items() if at <= current]
            for jid in due:
                self._retry.pop(jid, None)
                self.enqueue(jid)
            return len(due)

    def request_cancel(self, job_id: str) -> None:
        with self._lock:
            self._cancel.add(job_id)

    def is_cancel_requested(self, job_id: str) -> bool:
        with self._lock:
            return job_id in self._cancel

    def push_dlq(self, record: dict[str, Any]) -> None:
        with self._lock:
            self._dlq.append(copy.deepcopy(record))

    def list_dlq(self, limit: int = 50) -> list[dict[str, Any]]:
        with self._lock:
            return copy.deepcopy(self._dlq[-max(1, limit):])


class RedisJobStore(JobStore):
    """Redis Streams 持久化任务存储。"""

    backend = "redis"
    persistent = True

    def __init__(
        self,
        client: Any,
        *,
        queue_name: str | None = None,
        group_name: str | None = None,
        ttl_seconds: int | None = None,
    ) -> None:
        self._client = client
        self.queue_name = (queue_name or settings.job_queue_name or "diagnose").strip()
        self.group = (group_name or settings.job_consumer_group or "appliance-doctor-workers").strip()
        self.ttl = max(1, int(settings.job_ttl_seconds if ttl_seconds is None else ttl_seconds))
        self.stream_key = job_stream_key(self.queue_name)
        self.retry_key = job_retry_key(self.queue_name)
        self.dlq_key = job_dlq_key(self.queue_name)
        self._group_lock = threading.Lock()
        self._group_ready = False

    @classmethod
    def from_url(
        cls,
        url: str,
        *,
        queue_name: str | None = None,
        group_name: str | None = None,
        ttl_seconds: int | None = None,
    ) -> "RedisJobStore":
        import redis

        client = redis.from_url(
            url,
            decode_responses=True,
            socket_connect_timeout=1.0,
            socket_timeout=10.0,
        )
        client.ping()
        return cls(client, queue_name=queue_name, group_name=group_name, ttl_seconds=ttl_seconds)

    # ---------------------------------------------------------------- 基础
    def ping(self) -> bool:
        return bool(self._client.ping())

    def _ensure_group(self) -> None:
        if self._group_ready:
            return
        with self._group_lock:
            if self._group_ready:
                return
            try:
                self._client.xgroup_create(self.stream_key, self.group, id="0", mkstream=True)
            except Exception as exc:  # noqa: BLE001 - 已存在消费组时 Redis 抛 BUSYGROUP
                if "BUSYGROUP" not in str(exc):
                    raise
            self._group_ready = True

    def _dump(self, job: dict[str, Any]) -> str:
        return json.dumps(job, ensure_ascii=False, default=str)

    def _load(self, raw: Any) -> dict[str, Any] | None:
        if raw is None:
            return None
        try:
            data = json.loads(raw)
        except (TypeError, ValueError):
            return None
        return data if isinstance(data, dict) else None

    def create_job(self, job: dict[str, Any]) -> None:
        self._client.set(job_record_key(str(job["job_id"])), self._dump(job), ex=self.ttl)

    def get_job_record(self, job_id: str) -> dict[str, Any] | None:
        return self._load(self._client.get(job_record_key(job_id)))

    def save_job(self, job: dict[str, Any]) -> None:
        self._client.set(job_record_key(str(job["job_id"])), self._dump(job), ex=self.ttl)

    def delete_job(self, job_id: str) -> None:
        self._client.delete(job_record_key(job_id), job_cancel_key(job_id))
        self._client.zrem(self.retry_key, job_id)

    # ---------------------------------------------------------------- 队列
    def enqueue(self, job_id: str) -> None:
        self._ensure_group()
        self._client.xadd(self.stream_key, {"job_id": job_id})

    @staticmethod
    def _parse_messages(raw: Any) -> list[tuple[str, str]]:
        out: list[tuple[str, str]] = []
        if not raw:
            return out
        for stream_entry in raw:
            if not stream_entry or len(stream_entry) < 2:
                continue
            messages = stream_entry[1] or []
            for item in messages:
                if not item or len(item) < 2:
                    continue
                msg_id, fields = item[0], item[1]
                if isinstance(fields, dict) and fields.get("job_id"):
                    out.append((str(msg_id), str(fields["job_id"])))
        return out

    def dequeue(self, consumer: str, block_ms: int, count: int = 1) -> list[tuple[str, str]]:
        self._ensure_group()
        kwargs: dict[str, Any] = {"count": max(1, count)}
        if block_ms and block_ms > 0:
            kwargs["block"] = int(block_ms)
        raw = self._client.xreadgroup(self.group, consumer, {self.stream_key: ">"}, **kwargs)
        return self._parse_messages(raw)

    def ack(self, message_id: str) -> None:
        self._client.xack(self.stream_key, self.group, message_id)

    def reclaim(self, consumer: str, min_idle_ms: int, count: int = 10) -> list[tuple[str, str]]:
        self._ensure_group()
        raw = self._client.xautoclaim(
            self.stream_key,
            self.group,
            consumer,
            min_idle_time=max(0, int(min_idle_ms)),
            start_id="0-0",
            count=max(1, count),
        )
        if not isinstance(raw, (list, tuple)) or len(raw) < 2:
            return []
        out: list[tuple[str, str]] = []
        for item in raw[1] or []:
            if not item or len(item) < 2:
                continue
            msg_id, fields = item[0], item[1]
            if isinstance(fields, dict) and fields.get("job_id"):
                out.append((str(msg_id), str(fields["job_id"])))
        return out

    # ---------------------------------------------------------------- 重试 / 取消 / DLQ
    def schedule_retry(self, job_id: str, due_at: float) -> None:
        self._client.zadd(self.retry_key, {job_id: float(due_at)})

    def promote_due_retries(self, now: float | None = None) -> int:
        current = now_ts() if now is None else now
        due = self._client.zrangebyscore(self.retry_key, "-inf", current, start=0, num=100)
        promoted = 0
        for job_id in due or []:
            jid = str(job_id)
            # ZREM 原子抢锁，避免多个 worker 重复推进同一重试
            if not self._client.zrem(self.retry_key, jid):
                continue
            job = self.get_job_record(jid)
            if not job or job.get("status") in TERMINAL_STATUSES:
                continue
            if self.is_cancel_requested(jid) or job.get("cancel_requested"):
                job.update(status="cancelled", finished_at=now_ts(), updated=now_ts(), error="任务已取消")
                self.save_job(job)
                continue
            current_now = now_ts() if now is None else now
            job.update(status="queued", updated=current_now)
            self.save_job(job)
            self.enqueue(jid)
            promoted += 1
        return promoted

    def request_cancel(self, job_id: str) -> None:
        self._client.set(job_cancel_key(job_id), "1", ex=self.ttl)

    def is_cancel_requested(self, job_id: str) -> bool:
        return bool(self._client.exists(job_cancel_key(job_id)))

    def push_dlq(self, record: dict[str, Any]) -> None:
        self._ensure_group()
        fields = {
            "job_id": str(record.get("job_id", "")),
            "error": str(record.get("error", ""))[:500],
            "attempts": str(record.get("attempts", 0)),
            "dead_at": str(record.get("dead_at", now_ts())),
            "reason": str(record.get("reason", "terminal_error")),
            "status": str(record.get("status", "error")),
        }
        self._client.xadd(self.dlq_key, fields)

    def list_dlq(self, limit: int = 50) -> list[dict[str, Any]]:
        raw = self._client.xrevrange(self.dlq_key, max="+", min="-", count=max(1, limit))
        out: list[dict[str, Any]] = []
        for entry_id, fields in raw or []:
            item = dict(fields or {})
            item["entry_id"] = str(entry_id)
            out.append(item)
        return out


# ---------------------------------------------------------------- 全局 store 工厂
_store: JobStore | None = None
_store_lock = threading.Lock()


def set_job_store(store: JobStore | None) -> None:
    """注入 store（测试/worker 显式使用）；传 None 清除。"""
    global _store
    with _store_lock:
        _store = store


def reset_job_store() -> None:
    """清除全局 store 缓存（测试隔离；不删除 Redis 数据）。"""
    set_job_store(None)


def get_job_store() -> JobStore:
    """API/服务进程使用的 store：Redis 可用时持久化，否则内存降级（本地 demo）。"""
    global _store
    with _store_lock:
        if _store is not None:
            return _store
        url = (settings.redis_url or "").strip()
        if url:
            try:
                _store = RedisJobStore.from_url(url)
                return _store
            except Exception:  # noqa: BLE001 - Redis 不可用回退内存，保证本地可演示
                _store = None
        _store = InMemoryJobStore()
        return _store


def create_redis_job_store(
    *,
    queue_name: str | None = None,
    group_name: str | None = None,
) -> RedisJobStore:
    """Worker 专用：必须连接 Redis，失败直接抛出（由 CLI 打印清晰错误并退出）。"""
    url = (settings.redis_url or "").strip()
    if not url:
        raise RuntimeError("未配置 REDIS_URL，无法启动持久化 Worker")
    return RedisJobStore.from_url(url, queue_name=queue_name, group_name=group_name)
