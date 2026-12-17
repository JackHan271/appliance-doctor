"""内置公开知识库（data/knowledge，原创整理 + 公开来源）回归测试。"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

import ingest
from app import index_ops
from app.config import settings

REPO_ROOT = Path(__file__).resolve().parents[2]
DATA_DIR = REPO_ROOT / "data"
KNOWLEDGE_FILE = DATA_DIR / "knowledge" / "refrigerator_open_knowledge.json"


def test_knowledge_source_file_has_provenance_and_license() -> None:
    data = json.loads(KNOWLEDGE_FILE.read_text(encoding="utf-8"))
    items = data["items"]
    assert len(items) >= 15
    ids = [item["id"] for item in items]
    assert len(ids) == len(set(ids))
    assert "CC0" in data["content_license"]
    for item in items:
        assert item["title"].strip()
        assert item["text"].strip()
        assert item.get("source_title")
        assert item.get("source_license")
        assert item.get("category")


def test_build_knowledge_docs_converts_items_with_attribution(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "data_dir", DATA_DIR)
    docs = ingest.build_knowledge_docs()
    data = json.loads(KNOWLEDGE_FILE.read_text(encoding="utf-8"))
    assert len(docs) == len(data["items"])
    doc_ids = [d["doc_id"] for d in docs]
    assert len(doc_ids) == len(set(doc_ids))
    assert all(d["doc_id"].startswith("knowledge:") for d in docs)
    assert all(d["source"] == "manual" for d in docs)
    assert all(d["title"].startswith("[公开知识] ") for d in docs)
    assert all("来源：" in d["text"] and "来源许可：" in d["text"] for d in docs)
    # 公开知识不含厂商手册原文，只包含本项目的原创中文整理与来源说明
    assert any("停电" in d["text"] and "4 小时" in d["text"] for d in docs)
    assert any("门封" in d["text"] for d in docs)
    assert any("故障码" in d["text"] for d in docs)


def test_build_knowledge_docs_returns_empty_when_dir_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    assert ingest.build_knowledge_docs() == []


def test_collect_docs_includes_public_knowledge_even_without_manuals(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "data_dir", DATA_DIR)
    docs_by_source, stats = ingest.collect_docs(include_manuals=False)
    assert docs_by_source["fault_code"]
    assert stats["knowledge"] >= 15
    manual_docs = docs_by_source["manual"]
    assert len(manual_docs) == stats["knowledge"]
    assert all(d["source"] == "manual" for d in manual_docs)
    assert all(d["doc_id"].startswith("knowledge:") for d in manual_docs)
    # 故障码与公开知识分库
    assert all(d["source"] == "fault_code" for d in docs_by_source["fault_code"])


def test_manifest_records_knowledge_files_and_license(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "data_dir", DATA_DIR)
    docs_by_source, _ = ingest.collect_docs(include_manuals=False)
    manifest = index_ops.build_manifest(
        docs_by_source,
        DATA_DIR,
        include_manuals=False,
        generated_at="2026-12-17T00:00:00+00:00",
    )
    knowledge_files = [f for f in manifest["files"] if f["path"].startswith("knowledge/")]
    assert any(f["path"] == "knowledge/refrigerator_open_knowledge.json" for f in knowledge_files)
    assert all("CC0" in f["license"] for f in knowledge_files)
    assert manifest["document_count"] == len(docs_by_source["fault_code"]) + len(docs_by_source["manual"])
    assert manifest["source_counts"]["manual"] == len(docs_by_source["manual"])
    # 再次构建 corpus_version 确定性不变
    manifest2 = index_ops.build_manifest(
        docs_by_source,
        DATA_DIR,
        include_manuals=False,
        generated_at="2026-12-18T00:00:00+00:00",
    )
    assert manifest["corpus_version"] == manifest2["corpus_version"]
