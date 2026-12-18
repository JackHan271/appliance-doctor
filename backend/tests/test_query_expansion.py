# -*- coding: utf-8 -*-
"""查询同义词扩展 + 条件 Multi-Query RAG-Fusion 离线测试。"""
from __future__ import annotations

from typing import Any

import pytest

from app import observability, offline, query_expansion, rag
from app.config import settings


def test_synonym_expansions_cover_colloquial_groups() -> None:
    cooling = query_expansion.expand_synonym_queries("海尔冰箱不制冷", max_expansions=2)
    assert len(cooling) == 1
    assert "制冷不足" in cooling[0] and "温度过高" in cooling[0]
    assert cooling[0].startswith("海尔冰箱不制冷")

    water = query_expansion.expand_synonym_queries("冰箱底下漏水", max_expansions=2)
    assert water and "排水孔" in water[0] and "堵塞" in water[0]

    noise = query_expansion.expand_synonym_queries("冰箱晚上异响", max_expansions=2)
    assert noise and "噪音" in noise[0] and "压缩机" in noise[0]

    power = query_expansion.expand_synonym_queries("冰箱不通电", max_expansions=2)
    assert power and "跳闸" in power[0] and "漏电保护" in power[0]

    # 多组触发时受 max_expansions 限制；无触发词保持空列表
    multi = query_expansion.expand_synonym_queries("冰箱不制冷而且漏水", max_expansions=1)
    assert len(multi) == 1
    assert query_expansion.expand_synonym_queries("海尔冰箱 E1", max_expansions=2) == []
    assert query_expansion.expand_synonym_queries("", max_expansions=2) == []


def test_top1_confidence_high_vs_vague() -> None:
    hit = {
        "title": "海尔冰箱 故障码 E1",
        "text": "海尔冰箱 故障码 E1：冷藏室传感器短路或断路。安全等级 red。",
    }
    high = query_expansion.estimate_top1_confidence("海尔 冷藏室不制冷 E1", hit)
    vague = query_expansion.estimate_top1_confidence("我家冰箱最近有点不对劲", hit)
    assert high > settings.rag_multi_query_confidence_threshold
    assert vague < settings.rag_multi_query_confidence_threshold
    assert query_expansion.estimate_top1_confidence("", hit) == 0.0
    assert query_expansion.estimate_top1_confidence("冰箱", None) == 0.0


def test_parse_multi_query_and_offline_mock() -> None:
    original = "冰箱有点不对劲"
    parsed = query_expansion.parse_multi_query_response(
        '{"queries": ["冰箱 不制冷 排查", "冰箱 有异味 原因", "冰箱 不制冷 排查", "冰箱 噪音 原因", "x"]}',
        original,
        max_count=3,
    )
    assert parsed == ["冰箱 不制冷 排查", "冰箱 有异味 原因", "冰箱 噪音 原因"]
    raw_list = query_expansion.parse_multi_query_response(
        f'["{original}", "冰箱 电源 检查", ""]', original, max_count=3
    )
    assert raw_list == ["冰箱 电源 检查"]
    assert query_expansion.parse_multi_query_response("not json", original) == []
    assert query_expansion.parse_multi_query_response("{}", original) == []

    mock_raw = offline.mock_llm_text(
        prompt=query_expansion.build_multi_query_prompt(original, 3),
        system=query_expansion.QUERY_EXPAND_SYSTEM,
        task="query_expand",
    )
    assert len(query_expansion.parse_multi_query_response(mock_raw, original, max_count=3)) == 3


def _variant_result(tags: list[str]) -> tuple[list[str], dict[str, dict[str, Any]], dict[str, int]]:
    docs = [f"文档 {t} 内容" for t in tags]
    hits = {
        f"文档 {t} 内容": {
            "text": f"文档 {t} 内容",
            "doc_id": f"doc:{t}",
            "source": "manual",
            "title": f"标题 {t}",
            "page": None,
        }
        for t in tags
    }
    detail = {"fault_code_dense": 0, "fault_code_sparse": 0, "manual_dense": len(tags), "manual_sparse": 0}
    return docs, hits, detail


def test_retrieve_hits_synonym_expansion_fuses_rrf(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "cache_enabled", False)
    monkeypatch.setattr(settings, "rag_synonym_expansion_enabled", True)
    monkeypatch.setattr(settings, "rag_synonym_max_expansions", 2)
    monkeypatch.setattr(settings, "rag_multi_query_enabled", False)
    calls: list[str] = []

    def fake_collect(query: str, n: int):
        calls.append(query)
        if "制冷不足" in query:
            return _variant_result(["B", "C"])
        return _variant_result(["A", "B"])

    monkeypatch.setattr(rag, "_collect_variant_candidates", fake_collect)
    monkeypatch.setattr(rag, "rerank", lambda _q, candidates, top_k: list(candidates[:top_k]))
    observability.start_trace()
    hits = rag.retrieve_hits("冰箱不制冷", top_k=3)
    trace = observability.finish_trace()
    assert len(calls) == 2 and "制冷不足" in calls[1]
    # RRF：B 在两个查询都出现排第一；A、C 各出现一次（A 在原查询中排名更高）
    assert [h["doc_id"] for h in hits] == ["doc:B", "doc:A", "doc:C"]
    span = next(s for s in (trace or {}).get("spans", []) if s["name"] == "rag.retrieve")
    assert span["meta"]["synonym_queries"]
    assert span["meta"]["multi_query_used"] is False
    assert len(span["meta"]["queries_used"]) == 2


def test_retrieve_hits_multi_query_only_when_low_confidence(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "cache_enabled", False)
    monkeypatch.setattr(settings, "rag_synonym_expansion_enabled", False)
    monkeypatch.setattr(settings, "rag_multi_query_enabled", True)
    monkeypatch.setattr(settings, "rag_multi_query_confidence_threshold", 0.35)
    calls: list[str] = []
    generated: list[tuple[str, int]] = []

    hit_a = {
        "text": "冰箱使用注意事项与摆放通风内容。",
        "doc_id": "doc:base",
        "source": "manual",
        "title": "冰箱使用注意事项",
        "page": None,
    }
    hit_b = {
        "text": "门封条清洁与温度设置排查。",
        "doc_id": "doc:variant1",
        "source": "manual",
        "title": "门封条清洁",
        "page": None,
    }
    hit_c = {
        "text": "排水孔堵塞清理说明。",
        "doc_id": "doc:variant2",
        "source": "manual",
        "title": "排水孔清理",
        "page": None,
    }

    def fake_collect(query: str, n: int):
        calls.append(query)
        if "variant1" in query:
            return [hit_b["text"]], {hit_b["text"]: dict(hit_b)}, {}
        if "variant2" in query:
            return [hit_c["text"]], {hit_c["text"]: dict(hit_c)}, {}
        return [hit_a["text"]], {hit_a["text"]: dict(hit_a)}, {}

    monkeypatch.setattr(rag, "_collect_variant_candidates", fake_collect)
    monkeypatch.setattr(rag, "rerank", lambda _q, candidates, top_k: list(candidates[:top_k]))
    def fake_generate(query: str, count: int = 3) -> list[str]:
        generated.append((query, count))
        return ["variant1", "variant2"]

    monkeypatch.setattr(rag, "generate_multi_query_variants", fake_generate)
    observability.start_trace()
    hits = rag.retrieve_hits("我家冰箱最近有点不对劲", top_k=3)
    trace = observability.finish_trace()
    assert generated and calls == ["我家冰箱最近有点不对劲", "variant1", "variant2"]
    assert {h["doc_id"] for h in hits} == {"doc:base", "doc:variant1", "doc:variant2"}
    span = next(s for s in (trace or {}).get("spans", []) if s["name"] == "rag.retrieve")
    assert span["meta"]["multi_query_used"] is True
    assert span["meta"]["multi_query_queries"] == ["variant1", "variant2"]
    assert span["meta"]["top1_confidence"] < settings.rag_multi_query_confidence_threshold

    # 高置信查询不调用 Multi-Query LLM
    generated.clear()
    calls.clear()

    def fake_high(query: str, n: int):
        calls.append(query)
        text = "海尔冰箱 E1 冷藏室传感器短路或断路。"
        return [text], {
            text: {
                "text": text,
                "doc_id": "doc:high",
                "source": "fault_code",
                "title": "海尔冰箱 故障码 E1",
                "page": None,
            }
        }, {}

    monkeypatch.setattr(rag, "_collect_variant_candidates", fake_high)
    hits_high = rag.retrieve_hits("海尔冰箱 E1 冷藏室传感器短路或断路", top_k=3)
    assert generated == [] and calls == ["海尔冰箱 E1 冷藏室传感器短路或断路"]
    assert [h["doc_id"] for h in hits_high] == ["doc:high"]


def test_retrieve_hits_multi_query_failure_falls_back(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "cache_enabled", False)
    monkeypatch.setattr(settings, "rag_synonym_expansion_enabled", False)
    monkeypatch.setattr(settings, "rag_multi_query_enabled", True)
    monkeypatch.setattr(rag, "_collect_variant_candidates", lambda query, n: _variant_result(["A"]))
    monkeypatch.setattr(rag, "rerank", lambda _q, candidates, top_k: list(candidates[:top_k]))
    monkeypatch.setattr(rag, "generate_multi_query_variants", lambda query, count=3: [])
    hits = rag.retrieve_hits("我家冰箱最近有点不对劲", top_k=2)
    assert [h["doc_id"] for h in hits] == ["doc:A"]
