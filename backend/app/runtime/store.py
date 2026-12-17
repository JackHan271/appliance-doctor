# -*- coding: utf-8 -*-
"""运行时轻量存储：幂等键 + 限流计数器（P1-B01）。

设计要点：
- Redis 可用时使用原子操作：幂等 `SET NX EX`、限流 `INCR + EXPIRE`；
- Redis 未配置或不可用时安全降级到进程内实现（与 cache.py 的降级思路一致）；
- 键使用独立前缀 `idem:` / `ratelimit:`，绝不触碰 RedisSaver 的 checkpoint，
  也绝不使用 FLUSHDB/clear 全库清理；
- 结果 JSON 序列化，逻辑键经 sha256 缩短并避免用户输入直接进入 Redis key。
"""
from __future__ import annotations

import hashlib
import json
import threading
import time
from typing import Any, Callable, TypeVar

from ..config import settings
from ..core.errors import AppError, ErrorCode

T = TypeVar("T")

IDEM_PREFIX = "idem:"
RATE_PREFIX = "ratelimit:"
_PENDING_PAYLOAD = json.dumps({"state": "pending"}, ensure_ascii=False)

_memory_lock = threading.RLock()
# key -> (json_text, expires_at_monotonic/time.time)
_memory_kv: dict[str, tuple[str, float]] = {}
# key -> (count, expires_at)
_memory_rate: dict[str, tuple[int, float]] = {}

_redis_client: Any = None
_redis_url_checked: str | None = None


def reset_runtime_store() -> None:
    """清空进程内降级存储与 Redis 连接缓存（测试隔离用）。"""
    global _redis_client, _redis_url_checked
    with _memory_lock:
        _memory_kv.clear()
        _memory_rate.clear()
    _redis_client = None
    _redis_url_checked = None


def reset_runtime_state() -> None:
    """统一重置运行时模块状态（供测试 conftest 使用）。"""
    from . import jobs, resilience

    reset_runtime_store()
    resilience.reset_circuit_breakers()
    jobs.reset_job_store()


def _get_redis() -> Any | None:
    """惰性连接 Redis；未配置/连接失败返回 None（调用方自动走内存降级）。"""
    global _redis_client, _redis_url_checked
    url = (settings.redis_url or "").strip()
    if not url:
        return None
    if _redis_url_checked == url:
        return _redis_client
    _redis_url_checked = url
    try:
        import redis  # 可选依赖，requirements 已包含

        client = redis.from_url(
            url,
            decode_responses=True,
            socket_connect_timeout=0.5,
            socket_timeout=0.5,
        )
        client.ping()
        _redis_client = client
    except Exception:  # noqa: BLE001 - 存储降级不影响主流程
        _redis_client = None
    return _redis_client


# ---------------------------------------------------------------- 内存降级实现


def _purge_memory_locked(now: float | None = None) -> None:
    now = time.time() if now is None else now
    expired = [k for k, (_v, exp) in _memory_kv.items() if exp <= now]
    for k in expired:
        _memory_kv.pop(k, None)
    expired_rate = [k for k, (_c, exp) in _memory_rate.items() if exp <= now]
    for k in expired_rate:
        _memory_rate.pop(k, None)


def _memory_get(key: str) -> str | None:
    with _memory_lock:
        _purge_memory_locked()
        item = _memory_kv.get(key)
        return item[0] if item else None


def _memory_set(key: str, value: str, ttl: int) -> None:
    with _memory_lock:
        _purge_memory_locked()
        _memory_kv[key] = (value, time.time() + max(1, ttl))


def _memory_delete(key: str) -> None:
    with _memory_lock:
        _memory_kv.pop(key, None)


# ---------------------------------------------------------------- 幂等


def _idempotency_key(user_id: str, key: str) -> str:
    digest = hashlib.sha256(f"{user_id}:{key}".encode("utf-8")).hexdigest()
    return f"{IDEM_PREFIX}{digest}"


def _decode_idem(raw: str | None) -> tuple[str, Any] | None:
    if raw is None:
        return None
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return ("pending", None)
    if not isinstance(data, dict):
        return ("pending", None)
    if data.get("state") == "done":
        return ("done", data.get("result"))
    return ("pending", None)


def _in_progress_error() -> AppError:
    return AppError(
        "相同幂等键的请求正在处理中，请稍后重试",
        status_code=409,
        code=ErrorCode.IDEMPOTENCY_IN_PROGRESS,
        details={"reason": "idempotency_key_in_progress"},
    )


def acquire_idempotency(
    user_id: str,
    key: str,
    ttl: int | None = None,
) -> tuple[str, Any]:
    """尝试占用幂等键。

    返回 ("acquired", None) 表示本次可以执行；
    返回 ("completed", cached_result) 表示已完成，直接复用结果；
    处理中抛 409 IDEMPOTENCY_IN_PROGRESS。
    """
    ttl_seconds = max(1, int(settings.idempotency_ttl_seconds if ttl is None else ttl))
    storage_key = _idempotency_key(user_id, key)

    client = _get_redis()
    if client is not None:
        try:
            parsed = _decode_idem(client.get(storage_key))
            if parsed is not None:
                if parsed[0] == "done":
                    return ("completed", parsed[1])
                raise _in_progress_error()
            acquired = client.set(storage_key, _PENDING_PAYLOAD, nx=True, ex=ttl_seconds)
            if acquired:
                return ("acquired", None)
            parsed = _decode_idem(client.get(storage_key))
            if parsed is not None and parsed[0] == "done":
                return ("completed", parsed[1])
            raise _in_progress_error()
        except AppError:
            raise
        except Exception:  # noqa: BLE001 - Redis 故障降级到内存
            pass

    with _memory_lock:
        _purge_memory_locked()
        parsed = _decode_idem(_memory_kv[storage_key][0] if storage_key in _memory_kv else None)
        if parsed is not None:
            if parsed[0] == "done":
                return ("completed", parsed[1])
            raise _in_progress_error()
        _memory_kv[storage_key] = (_PENDING_PAYLOAD, time.time() + ttl_seconds)
    return ("acquired", None)


def complete_idempotency(
    user_id: str,
    key: str,
    result: Any,
    ttl: int | None = None,
) -> None:
    """写入已完成结果（覆盖 pending），供后续相同幂等键复用。"""
    ttl_seconds = max(1, int(settings.idempotency_ttl_seconds if ttl is None else ttl))
    storage_key = _idempotency_key(user_id, key)
    payload = json.dumps({"state": "done", "result": result}, ensure_ascii=False, default=str)

    client = _get_redis()
    if client is not None:
        try:
            client.set(storage_key, payload, ex=ttl_seconds)
            return
        except Exception:  # noqa: BLE001
            pass
    _memory_set(storage_key, payload, ttl_seconds)


def release_idempotency(user_id: str, key: str) -> None:
    """执行失败时释放幂等占位，允许调用方用同一幂等键重试。"""
    storage_key = _idempotency_key(user_id, key)
    client = _get_redis()
    if client is not None:
        try:
            client.delete(storage_key)
            return
        except Exception:  # noqa: BLE001
            pass
    _memory_delete(storage_key)


def run_idempotent_sync(
    user_id: str,
    key: str,
    fn: Callable[[], T],
    ttl: int | None = None,
) -> T:
    """同步执行 fn，并按 (user_id, key) 复用已完成结果 / 阻止并发重复执行。"""
    state, cached = acquire_idempotency(user_id, key, ttl=ttl)
    if state == "completed":
        return cached
    try:
        result = fn()
    except BaseException:
        release_idempotency(user_id, key)
        raise
    complete_idempotency(user_id, key, result, ttl=ttl)
    return result


# ---------------------------------------------------------------- 限流（固定窗口）


def enforce_rate_limit(
    scope: str,
    user_id: str,
    *,
    limit: int | None = None,
    window_seconds: int | None = None,
) -> dict[str, Any]:
    """按用户 + 路由的固定窗口限流；超限抛 429 RATE_LIMITED + Retry-After。"""
    lim = int(settings.rate_limit_per_minute if limit is None else limit)
    if lim <= 0:
        return {"allowed": True, "limit": 0, "remaining": None, "retry_after_seconds": 0}

    window = max(1, int(settings.rate_limit_window_seconds if window_seconds is None else window_seconds))
    now = time.time()
    window_id = int(now // window)
    reset_at = (window_id + 1) * window
    retry_after = max(1, int(reset_at - now + 0.999))
    digest = hashlib.sha256(f"{scope}:{user_id}".encode("utf-8")).hexdigest()[:24]
    storage_key = f"{RATE_PREFIX}{digest}:{window_id}"

    count: int | None = None
    client = _get_redis()
    if client is not None:
        try:
            count = int(client.incr(storage_key))
            if count == 1:
                client.expire(storage_key, window + 1)
        except Exception:  # noqa: BLE001
            count = None

    if count is None:
        with _memory_lock:
            _purge_memory_locked()
            entry = _memory_rate.get(storage_key)
            if entry is None or entry[1] <= now:
                count = 1
            else:
                count = entry[0] + 1
            _memory_rate[storage_key] = (count, reset_at)

    if count > lim:
        raise AppError(
            "请求过于频繁，请稍后重试",
            status_code=429,
            code=ErrorCode.RATE_LIMITED,
            details={
                "limit": lim,
                "window_seconds": window,
                "retry_after_seconds": retry_after,
            },
            headers={"Retry-After": str(retry_after)},
        )
    return {
        "allowed": True,
        "limit": lim,
        "remaining": max(0, lim - count),
        "retry_after_seconds": retry_after,
    }
