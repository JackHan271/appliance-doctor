from app.cache import _MemoryCache, make_generic_key, make_key


def test_memory_cache_set_get_and_clear():
    cache = _MemoryCache(maxsize=2, ttl=0)
    cache.set("a", "1")
    assert cache.get("a") == "1"
    assert len(cache) == 1
    cache.clear()
    assert cache.get("a") is None


def test_memory_cache_lru_eviction():
    cache = _MemoryCache(maxsize=2, ttl=0)
    cache.set("a", "1")
    cache.set("b", "2")
    assert cache.get("a") == "1"  # 访问 a 后 b 成为最久未使用
    cache.set("c", "3")
    assert cache.get("b") is None
    assert cache.get("a") == "1"
    assert cache.get("c") == "3"


def test_memory_cache_ttl_expires():
    cache = _MemoryCache(maxsize=2, ttl=-1)
    cache.set("a", "1")
    assert cache.get("a") is None


def test_cache_keys_are_deterministic_and_distinct():
    k1 = make_key("deepseek-chat", "sys", "prompt", 0.0)
    k2 = make_key("deepseek-chat", "sys", "prompt", 0.0)
    k3 = make_key("deepseek-chat", "sys", "other", 0.0)
    assert k1 == k2
    assert k1 != k3
    assert make_generic_key("rag", {"q": "x"}) == make_generic_key("rag", {"q": "x"})
