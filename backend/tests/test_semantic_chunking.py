# -*- coding: utf-8 -*-
"""语义 chunk（semantic chunking）离线测试。"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

import ingest
from app.chunking import semantic_chunk_with_offsets, split_semantic_units
from app.config import settings


def test_semantic_chunk_groups_similar_adjacent_sentences() -> None:
    text = (
        "冰箱门封条老化会导致冷气泄漏。门封条密封不严时应清洁或更换。"
        "制冷剂泄漏必须联系官方售后。压缩机故障需要专业检修。"
    )

    def fake_embed(sentences: list[str]) -> list[list[float]]:
        out = []
        for sentence in sentences:
            if "门封" in sentence:
                out.append([1.0, 0.0])
            else:
                out.append([0.0, 1.0])
        return out

    chunks = semantic_chunk_with_offsets(text, embed_fn=fake_embed, threshold=0.45, max_chars=120, min_chars=10)
    assert len(chunks) == 2
    assert "门封条老化" in chunks[0][0] and "门封条密封不严" in chunks[0][0]
    assert "制冷剂泄漏" in chunks[1][0] and "压缩机故障" in chunks[1][0]
    for chunk, offset in chunks:
        assert text[offset : offset + len(chunk)] == chunk
    assert "".join(chunk for chunk, _ in chunks) == text


def test_semantic_chunk_threshold_and_fallback_keep_content() -> None:
    two_sentences = "第一句关于温度设置。第二句关于门封清洁。"
    # 两个句子向量不同且阈值设高 → 各自成块
    strict = semantic_chunk_with_offsets(
        two_sentences,
        embed_fn=lambda _s: [[1.0, 0.0], [0.0, 1.0]],
        threshold=0.45,
        max_chars=200,
        min_chars=5,
    )
    assert len(strict) == 2

    # embedding 失败时回退到句子边界/长度切分，不丢内容、不抛异常
    text = "第一句关于温度设置。" * 4 + "第二句关于门封清洁。" * 4

    def broken(_sentences: list[str]) -> list[list[float]]:
        raise RuntimeError("embedding down")

    fallback = semantic_chunk_with_offsets(text, embed_fn=broken, max_chars=40, min_chars=10)
    assert fallback
    assert all(len(chunk) <= 42 for chunk, _ in fallback)
    assert "".join(chunk for chunk, _ in fallback).replace("\n", "") == text.replace("\n", "")


def test_split_long_sentence_without_punctuation_is_bounded() -> None:
    text = "A" * 120
    chunks = semantic_chunk_with_offsets(text, embed_fn=None, max_chars=50, min_chars=10)
    assert len(chunks) == 3
    assert all(len(chunk) <= 50 for chunk, _ in chunks)
    assert "".join(chunk for chunk, _ in chunks) == text
    units = split_semantic_units("第一段。\n第二段！第三段？", max_chars=100)
    assert [u[0] for u in units] == ["第一段。", "第二段！", "第三段？"]


def test_build_manual_docs_uses_semantic_chunks_with_pages(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    raw_dir = tmp_path / "manuals" / "raw"
    raw_dir.mkdir(parents=True)
    (raw_dir / "demo.pdf").write_bytes(b"x" * 200)
    page1 = "冰箱门封条老化会导致冷气泄漏。门封条密封不严时应清洁或更换。"
    page2 = "制冷剂泄漏必须联系官方售后。压缩机故障需要专业检修。"
    text = page1 + "\n" + page2
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    monkeypatch.setattr(settings, "semantic_chunk_enabled", True)
    monkeypatch.setattr(settings, "semantic_chunk_threshold", 0.45)
    monkeypatch.setattr(settings, "semantic_chunk_max_chars", 120)
    monkeypatch.setattr(settings, "semantic_chunk_min_chars", 10)
    monkeypatch.setattr(ingest, "_extract_pdf_with_pages", lambda _p: (text, [(0, 1), (len(page1) + 1, 2)]))

    def fake_embed(sentences: list[str]) -> list[list[float]]:
        return [[1.0, 0.0] if "门封" in s else [0.0, 1.0] for s in sentences]

    monkeypatch.setattr(ingest, "embed_texts", fake_embed)
    docs, stats = ingest.build_manual_docs()
    assert stats["files"][0]["name"] == "demo.pdf"
    assert len(docs) == 2
    assert all(d["source"] == "manual" and d["title"] == "demo.pdf" for d in docs)
    assert [d["page"] for d in docs] == [1, 2]
    assert docs[0]["doc_id"].startswith("manual:demo:p1:c")
    assert docs[1]["doc_id"].startswith("manual:demo:p2:c")
    assert "门封条" in docs[0]["text"] and "制冷剂" in docs[1]["text"]


def test_long_knowledge_item_splits_semantically_with_attribution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    knowledge_dir = tmp_path / "knowledge"
    knowledge_dir.mkdir(parents=True)
    long_text = "停电后应尽量保持冰箱门关闭并观察食物状态。" * 8 + "门封条老化会影响保温效果，请检查密封。" * 8
    payload = {
        "items": [
            {
                "id": "long_1",
                "title": "长知识条目",
                "text": long_text,
                "category": "food_safety",
                "source_title": "测试来源",
                "source_urls": ["https://example.invalid/source"],
                "source_license": "CC0-1.0",
            }
        ]
    }
    (knowledge_dir / "long.json").write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    monkeypatch.setattr(settings, "semantic_chunk_enabled", True)
    monkeypatch.setattr(settings, "semantic_chunk_threshold", 0.45)
    monkeypatch.setattr(settings, "semantic_chunk_max_chars", 120)
    monkeypatch.setattr(settings, "semantic_chunk_min_chars", 10)
    monkeypatch.setattr(ingest, "embed_texts", lambda texts: [[1.0, 0.0] for _ in texts])

    docs = ingest.build_knowledge_docs()
    assert len(docs) > 1
    assert [d["doc_id"] for d in docs] == [f"knowledge:long_1:c{i}" for i in range(1, len(docs) + 1)]
    assert all(d["title"] == "[公开知识] 长知识条目" for d in docs)
    assert all("来源：" in d["text"] and "来源许可：CC0-1.0" in d["text"] for d in docs)
    assert all(len(d["text"]) <= 120 + 80 for d in docs)
