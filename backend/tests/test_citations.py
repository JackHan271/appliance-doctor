# -*- coding: utf-8 -*-
"""P0-B11 引用溯源 RAG 离线测试（不联网、不连 Milvus/LLM、不需要 API key）。"""
from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

import ingest
from app import cache, rag
from app.citations import (
    INSUFFICIENT_NOTE,
    assign_citations,
    fault_code_hit,
    finalize_diagnosis,
    make_hit,
    normalize_hit,
)
from app.config import BASE_DIR, settings
from app.graph import diagnosis as dg
from app.schemas.diagnose import DiagnoseResponse
from app.services.diagnosis import run_diagnosis
from eval.evaluator import score_case, summarize_rows

DATA_DIR = BASE_DIR.parent / "data"


@pytest.fixture(autouse=True)
def _citation_defaults(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setattr(settings, "data_dir", DATA_DIR)
    monkeypatch.setattr(settings, "llm_mode", "mock")
    monkeypatch.setattr(settings, "embedding_mode", "mock")
    monkeypatch.setattr(settings, "rerank_mode", "mock")
    monkeypatch.setattr(settings, "cache_enabled", False)
    monkeypatch.setattr(settings, "audit_log_enabled", False)
    rag._bm25.clear()
    rag._bm25_tried.clear()
    yield
    rag._bm25.clear()
    rag._bm25_tried.clear()


# ---------------------------------------------------------------- 结构化来源与 fallback


def test_fallback_hit_fields_and_deterministic_ids() -> None:
    text = "海尔冰箱 故障码 E1：冷藏室传感器短路或断路。安全等级 red：涉及传感器，必须联系官方售后。"
    hit1 = normalize_hit(text)
    hit2 = normalize_hit(text)
    assert hit1 == hit2
    assert hit1 is not None
    assert hit1["source"] == "fault_code"
    assert hit1["doc_id"] == "fault_code:海尔冰箱:E1"
    assert "故障码 E1" in hit1["title"]
    assert hit1["page"] is None
    assert hit1["snippet"]
    assert hit1["metadata_fallback"] is True

    manual = normalize_hit("温度设置与门封保养说明", source="manual")
    assert manual is not None
    assert manual["source"] == "manual"
    assert manual["doc_id"].startswith("manual:")
    manual_again = normalize_hit("温度设置与门封保养说明", source="manual")
    assert manual_again is not None
    assert manual["doc_id"] == manual_again["doc_id"]
    assert manual["metadata_fallback"] is True
    assert normalize_hit("") is None
    assert normalize_hit(None) is None


def test_normalize_dense_hit_prefers_metadata_and_handles_legacy() -> None:
    dense = normalize_hit(
        {
            "entity": {
                "text": "手册第 3 页：清洁门封条与排水孔",
                "doc_id": "manual:demo:p3:c1",
                "title": "demo.pdf",
                "page": 3,
                "source": "manual",
            },
            "distance": 0.25,
        }
    )
    assert dense is not None
    assert dense["doc_id"] == "manual:demo:p3:c1"
    assert dense["title"] == "demo.pdf"
    assert dense["page"] == 3
    assert dense["score"] == 0.25
    assert dense["metadata_fallback"] is False

    legacy = normalize_hit({"entity": {"text": "冷藏室不制冷说明"}, "distance": 0.4}, source="manual")
    assert legacy is not None
    assert legacy["doc_id"].startswith("manual:")
    assert legacy["page"] is None
    assert legacy["metadata_fallback"] is True
    assert legacy["score"] == 0.4


def test_assign_citations_deduplicates_and_numbers() -> None:
    h1 = make_hit("fault_code", "海尔冰箱 故障码 E1：传感器故障", doc_id="d1", title="E1", page=None, score=1.0)
    h2 = make_hit("manual", "门封清洁说明", doc_id="d2", title="手册", page=4, score=0.5)
    cites = assign_citations([h1, h1, h2])
    assert [c["marker"] for c in cites] == ["[1]", "[2]"]
    assert cites[0]["doc_id"] == "d1" and cites[0]["source_label"] == "故障码库"
    assert cites[1]["page"] == 4 and cites[1]["source_label"] == "维修手册"
    assert all(c["used"] is True for c in cites)


def test_ingest_fault_code_docs_carry_metadata_and_keep_text_compatible() -> None:
    docs = ingest.build_fault_code_docs()
    chunks = ingest.build_fault_code_chunks()
    assert docs and [d["text"] for d in docs] == chunks
    sample = next(d for d in docs if "故障码 E1" in d["text"] and d["text"].startswith("海尔"))
    assert sample["source"] == "fault_code"
    assert sample["doc_id"].startswith("fault_code:")
    assert "故障码 E1" in sample["title"]
    assert sample["page"] is None


def test_build_manual_docs_maps_page_metadata(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    raw_dir = tmp_path / "manuals" / "raw"
    raw_dir.mkdir(parents=True)
    pdf = raw_dir / "demo.pdf"
    pdf.write_bytes(b"x" * 200)
    text = "第一页说明。\n" + "冰箱门封条清洁与温度设置注意事项。" * 20 + "\n第三页补充。"
    # 模拟两页：第一页 5 字符，第二页从偏移 6 开始
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    monkeypatch.setattr(ingest, "_extract_pdf_with_pages", lambda _p: (text, [(0, 1), (6, 2)]))
    docs, stats = ingest.build_manual_docs()
    assert stats["files"][0]["name"] == "demo.pdf"
    assert docs
    assert all(d["source"] == "manual" and d["title"] == "demo.pdf" for d in docs)
    assert all(d["page"] in (1, 2) for d in docs)
    assert docs[0]["doc_id"].startswith("manual:demo:p")


# ---------------------------------------------------------------- 检索入口兼容


def _fake_env(monkeypatch: pytest.MonkeyPatch) -> None:
    fault_text = "海尔冰箱 故障码 E1：冷藏室传感器短路或断路。安全等级 red：涉及传感器。"
    manual_text = "冰箱门封条清洁与温度设置说明。"

    def fake_search(source: str, _vec: list[float], top_k: int) -> list[dict]:
        if source == "fault_code":
            return [
                {
                    "entity": {
                        "text": fault_text,
                        "doc_id": "fault_code:haier:refrigerator:E1",
                        "title": "海尔冰箱 故障码 E1",
                        "source": "fault_code",
                    },
                    "distance": 0.1,
                }
            ]
        return [{"entity": {"text": manual_text}, "distance": 0.3}]

    monkeypatch.setattr(rag, "search", fake_search)
    monkeypatch.setattr(rag, "all_texts", lambda source: [fault_text] if source == "fault_code" else [manual_text])
    monkeypatch.setattr(rag, "embed_texts", lambda texts: [[0.1, 0.2, 0.3] for _ in texts])
    monkeypatch.setattr(rag, "rerank", lambda _q, candidates, top_k: list(candidates[:top_k]))


def test_retrieve_hits_structured_and_retrieve_text_compat(monkeypatch: pytest.MonkeyPatch) -> None:
    _fake_env(monkeypatch)
    hits = rag.retrieve_hits("冷藏室不制冷 E1", top_k=2)
    assert len(hits) == 2
    by_source = {h["source"]: h for h in hits}
    assert by_source["fault_code"]["doc_id"] == "fault_code:haier:refrigerator:E1"
    assert by_source["fault_code"]["metadata_fallback"] is False
    assert by_source["fault_code"]["page"] is None
    assert by_source["fault_code"]["score"] > 0
    assert by_source["manual"]["metadata_fallback"] is True
    assert by_source["manual"]["doc_id"].startswith("manual:")
    assert all({"doc_id", "source", "title", "page", "score", "snippet", "text"} <= set(h) for h in hits)
    assert rag.retrieve("冷藏室不制冷 E1", top_k=2) == [h["text"] for h in hits]
    assert rag.retrieve("", top_k=2) == []
    assert rag.retrieve_hits("", top_k=2) == []


def test_retrieve_hits_cache_key_does_not_reuse_legacy_list_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    _fake_env(monkeypatch)
    old_key = cache.make_generic_key("rag", "冷藏室不制冷 E1", 2, settings.rag_mode, rag.SOURCES)
    new_key = cache.make_generic_key("rag", "hits_v1", "冷藏室不制冷 E1", 2, settings.rag_mode, rag.SOURCES)
    assert old_key != new_key

    monkeypatch.setattr(settings, "cache_enabled", True)
    monkeypatch.setattr(cache, "_redis_checked", True)
    monkeypatch.setattr(cache, "_redis", None)
    monkeypatch.setattr(cache, "_memory", cache._MemoryCache(maxsize=64, ttl=60))
    cache.set_json(old_key, ["旧缓存文本"])
    hits = rag.retrieve_hits("冷藏室不制冷 E1", top_k=2)
    assert hits and all(isinstance(h, dict) for h in hits)
    assert cache.get_json(old_key) == ["旧缓存文本"]
    assert isinstance(cache.get_json(new_key), list)
    cache.clear()


# ---------------------------------------------------------------- 诊断图与响应层


def _state(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "brand": "海尔",
        "category": "refrigerator",
        "symptom": "冷藏室不制冷，屏幕显示 E1",
        "fault_code": "E1",
        "turn": 0,
        "max_turns": 3,
        "history": [],
        "hypotheses": [],
        "summary": "",
        "checked": [],
    }
    base.update(overrides)
    return base


def test_diagnose_emits_citations_for_code_and_rag_evidence(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(dg, "retrieve", lambda _q, top_k=3: ["冰箱门封条清洁与温度设置说明。"])
    result = dg.diagnose(_state())
    assert result["evidence_status"] == "supported"
    cites = result["citations"]
    assert len(cites) == 2
    assert [c["marker"] for c in cites] == ["[1]", "[2]"]
    assert cites[0]["source"] == "fault_code"
    assert cites[0]["doc_id"].startswith("fault_code:")
    assert cites[1]["source"] == "manual"
    assert cites[1]["doc_id"].startswith("manual:")
    assert result["evidence_hits"][0]["title"]
    # prompt/诊断文本在 graph 层保持稳定，编号在响应层追加
    assert "[1]" not in (result["diagnosis"] or "")


def test_diagnose_without_evidence_marks_insufficient_and_finalize_is_conservative(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(dg, "retrieve", None)
    result = dg.diagnose(_state(symptom="冰箱有异味", fault_code=None))
    assert result["citations"] == []
    assert result["evidence_status"] == "insufficient"
    final_text, status = finalize_diagnosis(result["diagnosis"], [], 0)
    assert status == "insufficient"
    assert final_text is not None and ("现有资料不足" in final_text or "无法" in final_text)
    # 空诊断也给保守话术
    empty_text, empty_status = finalize_diagnosis("", [], 0)
    assert empty_status == "insufficient" and empty_text and "现有资料不足" in empty_text

    supported_text, supported_status = finalize_diagnosis(
        "冷藏室传感器故障", [{"marker": "[1]"}, {"marker": "[2]"}], 2
    )
    assert supported_status == "supported"
    assert supported_text == "冷藏室传感器故障 [1] [2]"
    # 已包含编号时不重复追加
    assert finalize_diagnosis("结论 [1]", [{"marker": "[1]"}], 1)[0] == "结论 [1]"


def test_fault_code_hit_helper_and_response_schema() -> None:
    hit = fault_code_hit("海尔", "refrigerator", "e1", {"meaning": "冷藏室传感器故障", "level": "red"})
    assert hit["doc_id"] == "fault_code:冰箱:海尔:E1"
    assert hit["title"] == "海尔冰箱 故障码 E1"
    assert "citations" in DiagnoseResponse.model_fields
    assert "evidence_status" in DiagnoseResponse.model_fields


def test_run_diagnosis_annotates_citations_and_no_evidence(monkeypatch: pytest.MonkeyPatch) -> None:
    class _FakeGraph:
        def __init__(self, result: dict[str, Any]) -> None:
            self.result = result

        def invoke(self, *_args: Any, **_kwargs: Any) -> dict[str, Any]:
            return dict(self.result)

    base = {
        "diagnosis": "冷藏室传感器故障，建议联系售后。",
        "safety_level": "red",
        "safety_check": "维持 red",
        "hypotheses": ["传感器故障"],
        "turn": 1,
        "grounded": True,
        "grounding_notes": "",
        "trace": {},
    }
    cites = [{"index": 1, "marker": "[1]", "doc_id": "d1", "source": "fault_code", "title": "E1", "snippet": "..."}]
    monkeypatch.setattr(
        dg, "graph", _FakeGraph({**base, "evidence": ["故障码 E1 查表结果"], "citations": cites, "evidence_status": "supported"})
    )
    resp = run_diagnosis({"brand": "海尔", "symptom": "不制冷", "fault_code": "E1"})
    assert resp["status"] == "done"
    assert resp["diagnosis"] == "冷藏室传感器故障，建议联系售后。 [1]"
    assert resp["citations"] == cites
    assert resp["evidence_status"] == "supported"
    assert resp["evidence_count"] == 1

    monkeypatch.setattr(dg, "graph", _FakeGraph({**base, "evidence": [], "citations": [], "evidence_status": "insufficient"}))
    empty = run_diagnosis({"brand": "海尔", "symptom": "冰箱有异味"})
    assert empty["citations"] == [] and empty["evidence_status"] == "insufficient"
    assert INSUFFICIENT_NOTE.strip("（）")[:4] in (empty["diagnosis"] or "") or "现有资料不足" in (empty["diagnosis"] or "")


# ---------------------------------------------------------------- 评估指标


def _case() -> dict[str, Any]:
    return {
        "id": "x1",
        "brand": "海尔",
        "category": "refrigerator",
        "symptom": "E1",
        "fault_code": "E1",
        "expected_level": "red",
        "expected_keywords": ["传感器"],
        "reason": "r",
        "source": "hand",
    }


def test_evaluator_citation_coverage_and_accuracy() -> None:
    case = _case()
    evidence_text = "故障码 E1 查表结果：冷藏室传感器短路或断路；安全等级 red。"
    resp = {
        "status": "done",
        "safety_level": "red",
        "diagnosis": "冷藏室传感器故障 [1]",
        "evidence": [evidence_text],
        "evidence_status": "supported",
        "citations": [
            {
                "index": 1,
                "marker": "[1]",
                "doc_id": "d1",
                "source": "fault_code",
                "title": "海尔冰箱 故障码 E1",
                "page": None,
                "score": 1.0,
                "snippet": evidence_text[:30],
            }
        ],
    }
    row = score_case(case, resp, "done", {"latency_ms": 1.0, "tokens": 1, "cost_yuan": 0.0, "trace_id": "t"})
    assert row["citations_present"] is True
    assert row["citations_count"] == 1
    assert row["citations_valid_count"] == 1
    assert row["citations_traceable_count"] == 1
    assert row["evidence_status"] == "supported"

    summary = summarize_rows([row], [case])
    assert summary["citation"]["status"] == "ok"
    assert summary["citation"]["citation_coverage"] == 1.0
    assert summary["citation"]["citation_accuracy"] == 1.0
    assert summary["citation_coverage"] == 1.0 and summary["citation_accuracy"] == 1.0

    # 引用来源结构非法 / 与证据不匹配：不计 valid/traceable
    bad_resp = {
        **resp,
        "citations": [
            {"marker": "[1]", "doc_id": "", "source": "fault_code", "title": "x"},
            {"marker": "[2]", "doc_id": "d2", "source": "manual", "title": "手册", "snippet": "完全不存在的片段"},
        ],
    }
    bad_row = score_case(case, bad_resp, "done")
    assert bad_row["citations_count"] == 2
    assert bad_row["citations_valid_count"] == 1
    assert bad_row["citations_traceable_count"] == 0
    bad_summary = summarize_rows([bad_row], [case])
    assert bad_summary["citation"]["citation_accuracy"] == 0.0


def test_evaluator_legacy_without_citations_is_not_run_not_zero() -> None:
    case = _case()
    legacy_resp = {"status": "done", "safety_level": "red", "diagnosis": "冷藏室传感器故障"}
    row = score_case(case, legacy_resp, "done")
    assert row["citations_present"] is False
    summary = summarize_rows([row], [case])
    assert summary["citation"]["status"] == "not_run"
    assert summary["citation_coverage"] is None
    assert summary["citation_accuracy"] is None
