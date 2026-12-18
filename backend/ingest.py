# -*- coding: utf-8 -*-
"""统一语料入库：**分两个知识库**写入。

    fault_codes   ← 故障码知识（结构化、高置信）
    manual_chunks ← 中文手册文本（非结构化、补充）

用法（backend 目录、已激活 venv、Milvus 服务在线）：
    python ingest.py                # 全部：故障码 + 手册
    python ingest.py --no-manuals   # 只入故障码（快，适合验证链路）

设计要点：
1. 【故障码与手册分库】两类知识异构，混在一个 collection 里会互相竞争：
   实测 23 条故障码被 85 条手册完全淹没（手册片段更长、查询词重复更多）。
   分库后检索时按权重融合，从根上避免"数量多的压过权威度高的"。
2. 【剔除非中文语料】采集到的手册里有德语（海外型号）。
   中文 query 检索德语文本 = 纯噪声。用「中文字符占比」过滤，零依赖。
3. 【故障码扩写成自然语句】把 level 展开成安全说明，
   让片段本身可读、可被重排模型理解，也让证据核验有据可依。
4. 【幂等】每次 drop 后重建，避免像旧脚本那样反复运行导致语料重复累积
   （旧脚本用 init_collection 只建不删，跑 4 次就存了 4 份重复片段）。
"""
import argparse
import hashlib
import json
import re
import sys
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from app import index_ops
from app.chunking import semantic_chunk_with_offsets
from app.config import settings
from app.embedding import embed_texts
from app.vectordb import delete_doc_ids as vectordb_delete_doc_ids
from app.vectordb import drop, insert

# ---------------- 切分与过滤参数 ----------------
CHUNK_SIZE = 500          # 手册片段目标长度（字符）
OVERLAP = 50              # 相邻片段重叠
MIN_CHUNK = 30            # 过短片段丢弃
MIN_CJK_RATIO = 0.25      # 中文字符占比低于此值 → 判为非中文，丢弃
CJK_RE = re.compile(r"[一-鿿]")

# 安全等级 → 自然语言说明（写进语料，提升检索命中与证据可读性）
LEVEL_DESC = {
    "green": "安全等级 green：属表面操作（擦拭、调温、复位等），可安全自修。",
    "yellow": "安全等级 yellow：需打开盖板或接触内部部件，务必先断电再操作。",
    "red": "安全等级 red：涉及高压电 / 压缩机 / 制冷剂 / 主控板 / 传感器，"
           "必须联系官方售后，不提供自行拆机维修步骤。",
}


def cjk_ratio(text: str) -> float:
    """中文字符占比。用于判断片段是否为中文。"""
    if not text:
        return 0.0
    return len(CJK_RE.findall(text)) / len(text)


# ---------------- 语料一：故障码知识 ----------------
def build_fault_code_docs() -> list[dict]:
    """把故障码表扩写成自然语句片段，并附带结构化来源元数据。"""
    docs: list[dict] = []
    codes_dir = settings.data_dir / "fault_codes"
    for path in sorted(codes_dir.glob("*.json")):
        data = json.loads(path.read_text(encoding="utf-8"))
        brand = data.get("brand", "")
        brand_en = data.get("brand_en") or path.stem
        for cat_name, cat in (data.get("categories") or {}).items():
            cat_cn = {"refrigerator": "冰箱"}.get(cat_name, cat_name)
            groups = [("", cat.get("codes") or [])]

            for lt_cn, codes in groups:
                for c in codes:
                    code_raw = str(c.get("code", "") or "")
                    code_id = code_raw.replace("/", "_").replace(" ", "_").upper() or "UNKNOWN"
                    text = (
                        f"{brand}{cat_cn}{lt_cn} 故障码 {code_raw}：{c.get('meaning', '')}。"
                        f"{LEVEL_DESC.get(c.get('level', ''), '')}"
                    )
                    docs.append(
                        {
                            "text": text,
                            "doc_id": f"fault_code:{brand_en}:{cat_name}:{code_id}",
                            "source": "fault_code",
                            "title": f"{brand}{cat_cn}{lt_cn} 故障码 {code_raw}".strip(),
                            "page": None,
                        }
                    )
    return docs


def build_fault_code_chunks() -> list[str]:
    """兼容旧调用：只返回故障码分块文本（格式与历史版本完全一致）。"""
    return [d["text"] for d in build_fault_code_docs()]


# ---------------- 语料三：内置公开知识（原创整理，随仓库分发） ----------------
def build_knowledge_docs() -> list[dict]:
    """读取 data/knowledge/*.json 的公开知识条目，转为 manual 源文档。

    这些条目是项目原创中文整理（事实来源为 CDC / ENERGY STAR 等公开资料与
    项目自身安全规范），不包含受版权保护的厂商说明书原文；即使使用
    ``--no-manuals`` 也会入库，用于在无手册 PDF 时扩展 RAG 覆盖范围。
    """
    knowledge_dir = settings.data_dir / "knowledge"
    if not knowledge_dir.exists():
        return []
    docs: list[dict] = []
    for path in sorted(knowledge_dir.glob("*.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        items = data.get("items") if isinstance(data, dict) else data
        if not isinstance(items, list):
            continue
        for index, item in enumerate(items):
            if not isinstance(item, dict):
                continue
            text = str(item.get("text") or "").strip()
            if not text:
                continue
            title = str(item.get("title") or "").strip()
            item_id = str(item.get("id") or f"{path.stem}_{index + 1}").strip()
            urls = item.get("source_urls")
            if not urls and item.get("source_url"):
                urls = [item.get("source_url")]
            urls = [str(u) for u in (urls or []) if u]
            source_title = str(item.get("source_title") or "").strip()
            source_license = str(item.get("source_license") or "").strip()
            attribution_parts: list[str] = []
            if source_title:
                attribution_parts.append(f"来源：{source_title}")
            if urls:
                attribution_parts.append("链接：" + " ".join(urls))
            if source_license:
                attribution_parts.append(f"来源许可：{source_license}")
            raw_body = f"{title}：{text}" if title else text
            attribution = ("（" + "；".join(attribution_parts) + "）") if attribution_parts else ""
            chunks: list[tuple[str, int]] = [(raw_body, 0)]
            if settings.semantic_chunk_enabled and len(raw_body) > settings.semantic_chunk_max_chars:
                chunks = semantic_chunk_with_offsets(
                    raw_body,
                    embed_fn=embed_texts,
                    threshold=settings.semantic_chunk_threshold,
                    max_chars=settings.semantic_chunk_max_chars,
                    min_chars=settings.semantic_chunk_min_chars,
                )
            for chunk_no, (chunk_body, _offset) in enumerate(chunks, start=1):
                doc_id = (
                    f"knowledge:{item_id}"
                    if len(chunks) == 1
                    else f"knowledge:{item_id}:c{chunk_no}"
                )
                docs.append(
                    {
                        "text": chunk_body + attribution,
                        "doc_id": doc_id,
                        "source": "manual",
                        "title": f"[公开知识] {title}" if title else f"[公开知识] {item_id}",
                        "page": None,
                    }
                )
    return docs


# ---------------- 语料二：手册文本（仅中文） ----------------
def extract_pdf_text(pdf_path) -> str:
    from pypdf import PdfReader

    reader = PdfReader(str(pdf_path))
    return "\n".join((page.extract_text() or "") for page in reader.pages)


def _extract_pdf_with_pages(pdf_path) -> tuple[str, list[tuple[int, int]]]:
    """提取文本并记录每页起始偏移，用于把 chunk 映射回页码（1-based）。"""
    from pypdf import PdfReader

    reader = PdfReader(str(pdf_path))
    page_texts = [(page.extract_text() or "") for page in reader.pages]
    offsets: list[tuple[int, int]] = []
    pos = 0
    for page_no, text in enumerate(page_texts, start=1):
        offsets.append((pos, page_no))
        pos += len(text) + 1
    return "\n".join(page_texts), offsets


def _page_at_offset(offset: int, offsets: list[tuple[int, int]]) -> int:
    page_no = 1
    for start, number in offsets:
        if offset >= start:
            page_no = number
        else:
            break
    return page_no


def _legacy_chunk_text_with_offsets(text: str) -> list[tuple[str, int]]:
    """旧版固定窗口切分（仅当 SEMANTIC_CHUNK_ENABLED=0 时兼容使用）。"""
    out: list[tuple[str, int]] = []
    step = CHUNK_SIZE - OVERLAP
    for i in range(0, len(text), step):
        chunk = text[i : i + CHUNK_SIZE].strip()
        if len(chunk) >= MIN_CHUNK:
            out.append((chunk, i))
    return out


def chunk_text_with_offsets(
    text: str, *, embed_fn: Callable[[list[str]], list[list[float]]] | None = None
) -> list[tuple[str, int]]:
    """手册切分入口：默认语义分块（按句子边界 + embedding 相似度合并），
    关闭 SEMANTIC_CHUNK_ENABLED 时回退旧版固定窗口；embed_fn 不可用时自动退化。
    """
    if not text or not text.strip():
        return []
    if not settings.semantic_chunk_enabled:
        return _legacy_chunk_text_with_offsets(text)
    return semantic_chunk_with_offsets(
        text,
        embed_fn=embed_fn,
        threshold=settings.semantic_chunk_threshold,
        max_chars=settings.semantic_chunk_max_chars,
        min_chars=settings.semantic_chunk_min_chars,
    )


def chunk_text(text: str) -> list[str]:
    return [chunk for chunk, _ in chunk_text_with_offsets(text, embed_fn=embed_texts)]


def build_manual_docs() -> tuple[list[dict], dict]:
    """解析 raw/ 下所有 PDF，切分并过滤非中文片段，附带文件名/页码元数据。"""
    raw_dir = settings.data_dir / "manuals" / "raw"
    stats: dict = {"files": [], "skipped_non_cjk": 0}
    kept: list[dict] = []

    for pdf in sorted(raw_dir.glob("*.pdf")):
        if pdf.stat().st_size < 100:
            print(f"  跳过 {pdf.name}（文件过小/为空）")
            continue
        try:
            text, page_offsets = _extract_pdf_with_pages(pdf)
        except Exception as exc:  # noqa: BLE001
            print(f"  跳过 {pdf.name}（解析失败：{exc}）")
            continue

        chunks = chunk_text_with_offsets(
            text, embed_fn=embed_texts if settings.semantic_chunk_enabled else None
        )
        cjk_chunks = [(c, off) for c, off in chunks if cjk_ratio(c) >= MIN_CJK_RATIO]
        dropped = len(chunks) - len(cjk_chunks)
        stats["skipped_non_cjk"] += dropped
        stats["files"].append(
            {"name": pdf.name, "chunks": len(chunks), "kept": len(cjk_chunks), "dropped": dropped}
        )
        for chunk_no, (chunk, offset) in enumerate(cjk_chunks, start=1):
            page = _page_at_offset(offset, page_offsets)
            kept.append(
                {
                    "text": chunk,
                    "doc_id": f"manual:{pdf.stem}:p{page}:c{chunk_no}",
                    "source": "manual",
                    "title": pdf.name,
                    "page": page,
                }
            )
    return kept, stats


def build_manual_chunks() -> tuple[list[str], dict]:
    """兼容旧调用：返回手册分块文本与统计。"""
    docs, stats = build_manual_docs()
    return [d["text"] for d in docs], stats


# ---------------- 入库 ----------------
def _normalize_doc(item: Mapping[str, Any] | str, source: str) -> dict:
    if isinstance(item, str):
        return {"text": item, "doc_id": None, "source": source, "title": None, "page": None}
    text = str(item.get("text", ""))
    return {
        "text": text,
        "doc_id": item.get("doc_id"),
        "source": item.get("source") or source,
        "title": item.get("title"),
        "page": item.get("page"),
    }


def write_bank(
    source: str,
    docs: Sequence[Mapping[str, Any] | str],
    *,
    collection: str | None = None,
    embed_fn: Callable[[list[str]], list[list[float]]] | None = None,
    drop_existing: bool = True,
) -> None:
    """把一批语料写入指定知识库。

    接受结构化 docs（带 doc_id/title/page）或旧版纯文本列表；旧文本由检索侧 fallback 派生来源。
    默认兼容旧行为：drop 当前解析到的 collection 后重建；蓝绿构建时显式传 `collection`
    指向新版本物理 collection，且不会触碰 active collection。
    """
    normalized = [_normalize_doc(item, source) for item in docs]
    texts = [d["text"] for d in normalized]
    metadatas: list[dict] = [
        {k: d[k] for k in ("doc_id", "title", "page", "source") if d.get(k) is not None}
        if d.get("doc_id")
        else {}
        for d in normalized
    ]
    print(f"\n[{source}] 待入库 {len(texts)} 条" + (f" -> {collection}" if collection else ""))
    if drop_existing:
        drop(source, collection=collection)
    vectors = (embed_fn or embed_texts)(texts) if texts else []
    BATCH = 100
    for start in range(0, len(texts), BATCH):
        end = min(start + BATCH, len(texts))
        batch_meta = metadatas[start:end]
        insert(
            source,
            list(range(start, end)),
            vectors[start:end],
            texts[start:end],
            batch_meta if any(batch_meta) else None,
            collection=collection,
        )
        print(f"  已入库 {end}/{len(texts)}")


# ---------------------------------------------------------------- 增量入库 / 版本化构建

def _stable_doc_int_id(doc_id: str) -> int:
    """把 doc_id 映射为稳定的 63-bit 整数主键（增量 upsert 用，不依赖写入顺序）。"""
    return int(hashlib.sha256(doc_id.encode("utf-8")).hexdigest()[:15], 16)


def _indexed_docs(
    docs_by_source: Mapping[str, Sequence[Mapping[str, Any] | str]],
) -> dict[str, tuple[str, dict[str, Any]]]:
    """按 doc_id 索引规范化分块：doc_id -> (source, normalized_doc)。"""
    indexed: dict[str, tuple[str, dict[str, Any]]] = {}
    for source, docs in docs_by_source.items():
        for item in docs:
            normalized = _normalize_doc(item if isinstance(item, dict) else str(item), source)
            text = normalized["text"]
            doc_id = normalized.get("doc_id") or f"{source}:{index_ops.sha256_text(text)[:16]}"
            normalized["doc_id"] = doc_id
            normalized["source"] = source
            indexed[doc_id] = (source, normalized)
    return indexed


class VectordbIncrementalStore:
    """生产环境增量写入适配器：按 doc_id 删除旧行后插入新向量。"""

    def delete(self, source: str, doc_ids: Sequence[str], *, collection: str | None = None) -> int:
        return vectordb_delete_doc_ids(source, list(doc_ids), collection=collection)

    def write(
        self,
        source: str,
        docs: Sequence[Mapping[str, Any]],
        vectors: Sequence[Sequence[float]],
        *,
        collection: str | None = None,
    ) -> int:
        if not docs:
            return 0
        ids = [_stable_doc_int_id(str(d["doc_id"])) for d in docs]
        texts = [str(d["text"]) for d in docs]
        metas = [
            {k: d[k] for k in ("doc_id", "title", "page", "source") if d.get(k) is not None}
            for d in docs
        ]
        insert(source, ids, [list(v) for v in vectors], texts, metas, collection=collection)
        return len(docs)


def apply_incremental(
    docs_by_source: Mapping[str, Sequence[Mapping[str, Any] | str]],
    previous_manifest: Mapping[str, Any] | None,
    *,
    store: Any,
    embed_fn: Callable[[list[str]], list[list[float]]] | None = None,
    collection: str | None = None,
) -> dict[str, Any]:
    """按 manifest 差异做增量更新：未变化分块不重复 embedding/写入。

    store 需实现 `write(source, docs, vectors, collection=...)` 与
    `delete(source, doc_ids, collection=...)`（测试可注入 FakeStore）。
    """
    embed = embed_fn or embed_texts
    old_docs = {
        str(d.get("doc_id")): d
        for d in ((previous_manifest or {}).get("documents") or [])
        if isinstance(d, Mapping)
    }
    indexed = _indexed_docs(docs_by_source)

    added: list[str] = []
    updated: list[str] = []
    unchanged: list[str] = []
    by_source: dict[str, list[dict[str, Any]]] = {}
    for doc_id, (source, doc) in indexed.items():
        content_hash = index_ops.sha256_text(doc["text"])
        old = old_docs.get(doc_id)
        if old is None:
            added.append(doc_id)
        elif old.get("content_hash") != content_hash:
            updated.append(doc_id)
        else:
            unchanged.append(doc_id)
            continue
        by_source.setdefault(source, []).append({**doc, "content_hash": content_hash})

    removed_by_source: dict[str, list[str]] = {}
    for doc_id, old in old_docs.items():
        if doc_id not in indexed:
            source = str(old.get("source") or "manual")
            removed_by_source.setdefault(source, []).append(doc_id)

    embedded = 0
    for source in sorted(by_source):
        docs = sorted(by_source[source], key=lambda d: str(d["doc_id"]))
        vectors = embed([str(d["text"]) for d in docs]) if docs else []
        store.write(source, docs, vectors, collection=collection)
        embedded += len(docs)
    deleted = 0
    for source in sorted(removed_by_source):
        ids = sorted(removed_by_source[source])
        store.delete(source, ids, collection=collection)
        deleted += len(ids)

    return {
        "stats": {
            "added": len(added),
            "updated": len(updated),
            "removed": deleted,
            "unchanged": len(unchanged),
            "embedded": embedded,
        },
        "added": sorted(added),
        "updated": sorted(updated),
        "removed": sorted(doc_id for ids in removed_by_source.values() for doc_id in ids),
        "unchanged": sorted(unchanged),
    }


def build_versioned_index(
    docs_by_source: Mapping[str, Sequence[Mapping[str, Any] | str]],
    *,
    include_manuals: bool = True,
    data_dir: Path | None = None,
    embed_fn: Callable[[list[str]], list[list[float]]] | None = None,
    manifest_path: Path | None = None,
    state_path: Path | None = None,
) -> dict[str, Any]:
    """蓝绿重建：把新语料写入新的版本化 collection，登记版本但不切换 active。"""
    manifest = index_ops.build_manifest(
        docs_by_source, data_dir, include_manuals=include_manuals
    )
    version = str(manifest["corpus_version"])
    state = index_ops.load_index_state(state_path)
    if version in {state.get("active_version"), state.get("previous_version")}:
        return {
            "status": "already_active",
            "version": version,
            "collections": (state["versions"].get(version) or {}).get("collections") or {},
            "manifest": manifest,
            "manifest_path": str(manifest_path or index_ops.manifest_path()),
        }

    collections: dict[str, str] = {}
    for source in sorted(docs_by_source):
        docs = docs_by_source[source]
        if not docs:
            continue
        coll = index_ops.version_collection(source, version)
        collections[source] = coll
        write_bank(source, list(docs), collection=coll, embed_fn=embed_fn, drop_existing=True)

    saved_path = index_ops.save_manifest(manifest, manifest_path)
    index_ops.register_version(
        version,
        collections,
        manifest_hash=index_ops.manifest_content_hash(manifest),
        corpus_version=version,
        path=state_path,
    )
    return {
        "status": "built",
        "version": version,
        "collections": collections,
        "manifest": manifest,
        "manifest_path": str(saved_path),
    }


def collect_docs(include_manuals: bool = True) -> tuple[dict[str, list[dict]], dict[str, Any]]:
    """构建故障码/公开知识/手册分块（不写向量），返回 ({source: docs}, manual_stats)。"""
    fault_docs = build_fault_code_docs()
    knowledge_docs = build_knowledge_docs()
    manual_docs: list[dict] = list(knowledge_docs)
    manual_stats: dict[str, Any] = {"files": [], "skipped_non_cjk": 0, "knowledge": len(knowledge_docs)}
    if include_manuals:
        pdf_docs, pdf_stats = build_manual_docs()
        manual_docs.extend(pdf_docs)
        manual_stats["files"] = pdf_stats.get("files", [])
        manual_stats["skipped_non_cjk"] = pdf_stats.get("skipped_non_cjk", 0)
    docs_by_source: dict[str, list[dict]] = {}
    if fault_docs:
        docs_by_source["fault_code"] = fault_docs
    if manual_docs:
        docs_by_source["manual"] = manual_docs
    return docs_by_source, manual_stats


def check_manifest_current(
    *,
    manifest_path: Path | None = None,
    data_dir: Path | None = None,
    include_manuals: bool | None = None,
) -> dict[str, Any]:
    """重建当前语料 manifest 并与已保存 manifest 比较（不写盘）。"""
    saved = index_ops.load_manifest(manifest_path)
    if not saved:
        return {"ok": False, "errors": ["manifest 不存在，请先运行 ingest --manifest-only"], "diff": {}}
    use_manuals = bool(saved.get("include_manuals", True)) if include_manuals is None else include_manuals
    docs_by_source, _ = collect_docs(use_manuals)
    current = index_ops.build_manifest(
        docs_by_source,
        data_dir if data_dir is not None else settings.data_dir,
        include_manuals=use_manuals,
    )
    return index_ops.compare_manifests(saved, current)


def _print_corpus_plan(include_manuals: bool) -> dict[str, list[dict]]:
    print("=" * 56)
    print("构建语料")
    print("=" * 56)
    fault_docs = build_fault_code_docs()
    knowledge_docs = build_knowledge_docs()
    print(f"故障码知识：{len(fault_docs)} 条")
    print(f"内置公开知识（原创整理，随仓库分发）：{len(knowledge_docs)} 条")
    manual_docs: list[dict] = list(knowledge_docs)
    if not include_manuals:
        print("手册文本：已跳过（--no-manuals；内置公开知识仍会入库）")
    else:
        print("手册文本：")
        pdf_docs, stats = build_manual_docs()
        manual_docs.extend(pdf_docs)
        for f in stats["files"]:
            print(f"  {f['name']}: 切出 {f['chunks']} 段，"
                  f"保留 {f['kept']} 段，丢弃 {f['dropped']} 段（非中文）")
        print(f"  合计保留：{len(pdf_docs)} 条，丢弃非中文：{stats['skipped_non_cjk']} 条")
    docs_by_source: dict[str, list[dict]] = {}
    if fault_docs:
        docs_by_source["fault_code"] = fault_docs
    if manual_docs:
        docs_by_source["manual"] = manual_docs
    return docs_by_source


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--no-manuals", action="store_true", help="只处理故障码，跳过手册")
    parser.add_argument("--manifest-only", action="store_true", help="只生成语料 manifest，不写向量")
    parser.add_argument("--check-manifest", action="store_true", help="校验当前语料与已保存 manifest 一致")
    parser.add_argument("--incremental", action="store_true", help="按上一份 manifest 做增量更新（不重复写入未变化分块）")
    parser.add_argument("--evaluate-version", metavar="VERSION", help="对指定版本跑检索金标 IR 评估并记录门禁结论")
    parser.add_argument("--promote", metavar="VERSION", help="评估通过后把指定版本切换为 active")
    parser.add_argument("--eval-report", metavar="PATH", help="promote 时使用的评估报告 JSON（按 gate 阈值检查）")
    parser.add_argument("--force", action="store_true", help="显式跳过评估门禁（会被记录为 forced）")
    parser.add_argument("--rollback", action="store_true", help="回滚到 previous 索引版本")
    parser.add_argument("--index-status", action="store_true", help="查看索引 active/previous/versions 状态")
    args = parser.parse_args()

    if args.index_status:
        print(json.dumps(index_ops.index_status(), ensure_ascii=False, indent=2))
        return

    if args.evaluate_version:
        version = args.evaluate_version
        try:
            raw_result = index_ops.evaluate_retrieval_for_version(version)
            gate_result = index_ops.evaluate_retrieval_result(
                raw_result, min_recall_at_3=settings.index_min_recall_at_3
            )
            index_ops.record_evaluation(version, gate_result)
        except index_ops.IndexErrorBase as exc:
            print(f"评估失败：{exc}")
            sys.exit(1)
        print(json.dumps(
            {"version": version, "evaluation": gate_result, "raw_status": raw_result.get("status")},
            ensure_ascii=False, indent=2,
        ))
        sys.exit(0 if gate_result.get("status") == "passed" else 1)

    if args.rollback:
        try:
            result = index_ops.rollback_version()
        except index_ops.IndexErrorBase as exc:
            print(f"回滚失败：{exc}")
            sys.exit(1)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return

    if args.promote:
        eval_report = None
        if args.eval_report:
            eval_report = json.loads(Path(args.eval_report).read_text(encoding="utf-8"))
        try:
            result = index_ops.promote_version(args.promote, eval_report=eval_report, force=args.force)
        except index_ops.IndexErrorBase as exc:
            print(f"晋升失败：{exc}")
            sys.exit(1)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        print("提示：切换后请调用 /api/admin/reindex（或重启后端）刷新各进程 BM25 缓存。")
        return

    if args.check_manifest:
        result = check_manifest_current()
        print(json.dumps(result, ensure_ascii=False, indent=2))
        sys.exit(0 if result.get("ok") else 1)

    include_manuals = not args.no_manuals

    if args.manifest_only:
        docs_by_source, _ = collect_docs(include_manuals)
        if not docs_by_source:
            print("没有可入库的语料，退出。")
            sys.exit(1)
        manifest = index_ops.build_manifest(docs_by_source, settings.data_dir, include_manuals=include_manuals)
        path = index_ops.save_manifest(manifest)
        print(json.dumps(
            {"manifest_path": str(path), "corpus_version": manifest["corpus_version"],
             "document_count": manifest["document_count"], "source_counts": manifest["source_counts"]},
            ensure_ascii=False, indent=2,
        ))
        return

    docs_by_source = _print_corpus_plan(include_manuals)
    if not docs_by_source:
        print("没有可入库的语料，退出。")
        sys.exit(1)

    if args.incremental:
        previous = index_ops.load_manifest()
        print("\n开始增量入库（仅新增/变更分块会 embedding）...")
        result = apply_incremental(docs_by_source, previous, store=VectordbIncrementalStore())
        manifest = index_ops.build_manifest(docs_by_source, settings.data_dir, include_manuals=include_manuals)
        path = index_ops.save_manifest(manifest)
        print(json.dumps({"stats": result["stats"], "corpus_version": manifest["corpus_version"],
                          "manifest_path": str(path)}, ensure_ascii=False, indent=2))
        print("提示：增量入库后请调用 /api/admin/reindex 刷新各进程 BM25 缓存。")
        return

    print("\n开始蓝绿重建：写入新的版本化 collection（不切换 active）...")
    result = build_versioned_index(
        docs_by_source,
        include_manuals=include_manuals,
        data_dir=settings.data_dir,
    )
    print(json.dumps(
        {"status": result["status"], "version": result["version"],
         "collections": result["collections"], "manifest_path": result["manifest_path"]},
        ensure_ascii=False, indent=2,
    ))
    print(
        "\n新版本尚未生效。请先评估，再执行：\n"
        f"  python ingest.py --promote {result['version']} --eval-report eval/report.json\n"
        "或显式跳过评估（不推荐）：\n"
        f"  python ingest.py --promote {result['version']} --force"
    )


if __name__ == "__main__":
    main()
