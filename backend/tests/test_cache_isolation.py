from collections.abc import Iterator

import pytest

from app import cache
from app.cache import _MemoryCache


class FakeRedis:
    """只实现 cache.py 用到的最小 Redis 接口；禁止全库 clear/FLUSHDB。"""

    def __init__(self) -> None:
        self.data: dict[str, str] = {}
        self.setex_calls: list[tuple[str, int, str]] = []

    def ping(self) -> bool:
        return True

    def get(self, key: str) -> str | None:
        return self.data.get(key)

    def setex(self, key: str, ttl: int, value: str) -> bool:
        self.setex_calls.append((key, ttl, value))
        self.data[key] = value
        return True

    def scan_iter(self, match: str = "*", count: int | None = None) -> Iterator[str]:
        prefix = match[:-1] if match.endswith("*") else match
        for key in list(self.data):
            if key.startswith(prefix):
                yield key

    def delete(self, *keys: str) -> int:
        deleted = 0
        for key in keys:
            if key in self.data:
                del self.data[key]
                deleted += 1
        return deleted

    def clear(self) -> None:
        raise AssertionError("cache must not call Redis clear/FLUSHDB")

    def flushdb(self) -> None:
        raise AssertionError("cache must not call Redis FLUSHDB")


@pytest.fixture
def redis_cache(monkeypatch: pytest.MonkeyPatch) -> Iterator[FakeRedis]:
    fake = FakeRedis()
    monkeypatch.setattr(cache, "_redis", fake)
    monkeypatch.setattr(cache, "_redis_checked", True)
    monkeypatch.setattr(cache, "_memory", None)
    monkeypatch.setattr(cache.settings, "cache_enabled", True)
    monkeypatch.setattr(cache.settings, "cache_ttl", 60)
    cache._stats.update(hit=0, miss=0)
    yield fake
    cache._stats.update(hit=0, miss=0)


@pytest.fixture
def memory_cache(monkeypatch: pytest.MonkeyPatch) -> Iterator[_MemoryCache]:
    mem = _MemoryCache(maxsize=16, ttl=0)
    monkeypatch.setattr(cache, "_redis", None)
    monkeypatch.setattr(cache, "_redis_checked", True)
    monkeypatch.setattr(cache, "_memory", mem)
    monkeypatch.setattr(cache.settings, "cache_enabled", True)
    cache._stats.update(hit=0, miss=0)
    yield mem
    cache._stats.update(hit=0, miss=0)


def test_redis_invalidate_rag_keeps_checkpoint_and_llm(redis_cache: FakeRedis) -> None:
    cache.set("llm:keep", "llm-value")
    cache.set("rag:drop", "rag-value")
    cache.set("rag2:keep", "other-value")
    redis_cache.data["checkpoint:thread-1"] = "session-state"

    cache.invalidate("rag")

    assert redis_cache.data["checkpoint:thread-1"] == "session-state"
    assert redis_cache.data["cache:llm:keep"] == "llm-value"
    assert redis_cache.data["cache:rag2:keep"] == "other-value"
    assert "cache:rag:drop" not in redis_cache.data
    assert cache.get("llm:keep") == "llm-value"
    assert cache.get("rag:drop") is None


def test_redis_clear_only_removes_cache_namespace(redis_cache: FakeRedis) -> None:
    cache.set("llm:a", "1")
    cache.set("rag:b", "2")
    redis_cache.data["checkpoint:thread-1"] = "session-state"
    redis_cache.data["scheduler:lock"] = "held"

    cache.clear()

    assert redis_cache.data["checkpoint:thread-1"] == "session-state"
    assert redis_cache.data["scheduler:lock"] == "held"
    assert not [k for k in redis_cache.data if k.startswith("cache:")]
    assert cache.get("llm:a") is None


def test_redis_stats_reports_cache_namespace_size(redis_cache: FakeRedis) -> None:
    cache.set("llm:a", "1")
    cache.set("rag:b", "2")
    redis_cache.data["cache:stray"] = "manual"
    redis_cache.data["checkpoint:thread-1"] = "session-state"

    assert cache.get("llm:a") == "1"
    assert cache.get("llm:missing") is None

    result = cache.stats()
    assert result["backend"] == "redis"
    assert result["size"] == 3
    assert result["hit"] == 1
    assert result["miss"] == 1
    assert result["hit_rate"] == 0.5


def test_cache_disabled_is_noop_with_redis(
    redis_cache: FakeRedis, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cache.settings, "cache_enabled", False)

    cache.set("llm:a", "1")
    assert redis_cache.data == {}
    assert redis_cache.setex_calls == []
    assert cache.get("llm:a") is None


def test_cache_disabled_is_noop_with_memory(
    memory_cache: _MemoryCache, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cache.settings, "cache_enabled", False)

    cache.set("llm:a", "1")
    assert len(memory_cache) == 0
    assert cache.get("llm:a") is None


def test_memory_invalidate_and_clear_are_namespaced(memory_cache: _MemoryCache) -> None:
    cache.set("llm:a", "1")
    cache.set("rag:a", "2")
    cache.set("rag2:a", "3")

    cache.invalidate("rag")
    assert cache.get("rag:a") is None
    assert cache.get("llm:a") == "1"
    assert cache.get("rag2:a") == "3"

    cache.clear()
    assert cache.get("llm:a") is None
    assert cache.get("rag2:a") is None
