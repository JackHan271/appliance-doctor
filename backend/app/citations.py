# -*- coding: utf-8 -*-
"""引用溯源辅助模块（P0-B11）。

职责：
- 把检索命中规范化为结构化来源（doc_id/source/title/page/score/snippet/text）；
- 对现有仅含 text 的旧向量集合提供确定性 fallback 元数据；
- 为诊断证据生成可追溯引用编号，并实现“无证据不硬答”的响应后处理。

设计要点：
- 旧集合（vectordb 只存 id/vector/text）无需重新灌库即可工作：
  fault_code 从分块文本解析“故障码 X”，manual 使用文本哈希生成稳定 doc_id；
- 新入库语料（ingest.py）携带 doc_id/title/page 元数据；检索命中若带元数据优先采用，
  否则回退到确定性 fallback；
- 引用编号 `[1]`、`[2]` 与 evidence 顺序一致，不改变 LLM prompt，避免打乱离线 replay fixture。
"""
from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from hashlib import sha256
from typing import Any

SOURCE_LABELS: dict[str, str] = {
    "fault_code": "故障码库",
    "manual": "维修手册",
}

FAULT_CODE_PATTERN = re.compile(r"故障码\s*([A-Za-z0-9][A-Za-z0-9/\-]*)")
SNIPPET_LIMIT = 160

INSUFFICIENT_DIAGNOSIS = (
    "现有资料不足，无法确认具体原因，不建议据此自行维修；"
    "请补充品牌、故障码或症状细节，或联系官方售后/专业维修人员。"
)
INSUFFICIENT_NOTE = (
    "（现有资料不足，以上判断无法进一步确认，建议补充故障码/症状信息或联系官方售后。）"
)


def _compact_text(text: str) -> str:
    return re.sub(r"\s+", " ", text or "").strip()


def make_snippet(text: str, limit: int = SNIPPET_LIMIT) -> str:
    """生成紧凑片段摘要（用于 citations 展示，不替代完整证据）。"""
    compact = _compact_text(text)
    if len(compact) <= limit:
        return compact
    return compact[:limit] + "…"


def _text_hash(text: str) -> str:
    return sha256(text.encode("utf-8")).hexdigest()[:16]


def infer_source(text: str) -> str:
    """根据分块文本推断来源；仅用于调用方未显式给 source 的兼容场景。"""
    return "fault_code" if "故障码" in (text or "") else "manual"


def fallback_doc_id(source: str, text: str) -> str:
    """旧集合/纯文本命中的确定性 doc_id。

    fault_code：从“故障码 E1”格式解析出 `fault_code:<品牌品类>:<CODE>`；
    manual：`manual:<文本 sha256 前 16 位>`（同文本稳定，换库不漂移）。
    """
    raw = text or ""
    if source == "fault_code":
        match = FAULT_CODE_PATTERN.search(raw)
        if match:
            code = match.group(1).strip().upper()
            prefix = raw[: match.start()].strip()
            brand_part = prefix.split()[0] if prefix else "unknown"
            return f"fault_code:{brand_part}:{code}"
        return f"fault_code:{_text_hash(raw)}"
    return f"manual:{_text_hash(raw)}"


def fallback_title(source: str, text: str) -> str:
    raw = _compact_text(text)
    if source == "fault_code":
        match = FAULT_CODE_PATTERN.search(raw)
        if match:
            code = match.group(1).strip().upper()
            prefix = raw[: match.start()].strip()
            return f"{prefix} 故障码 {code}".strip()
        return f"故障码片段 {_text_hash(raw)[:8]}"
    if raw:
        return raw[:28] + ("…" if len(raw) > 28 else "")
    return f"维修手册片段 {_text_hash(raw)[:8]}"


def make_hit(
    source: str,
    text: str,
    *,
    doc_id: str | None = None,
    title: str | None = None,
    page: int | None = None,
    score: float | None = None,
    metadata_fallback: bool | None = None,
) -> dict[str, Any]:
    """构造统一结构的检索命中对象。"""
    src = source if source in SOURCE_LABELS else infer_source(text)
    full_text = text or ""
    has_meta = bool(doc_id and title)
    used_fallback = (not has_meta) if metadata_fallback is None else metadata_fallback
    resolved_id = doc_id or fallback_doc_id(src, full_text)
    resolved_title = title or fallback_title(src, full_text)
    resolved_page: int | None = None
    if isinstance(page, int) and not isinstance(page, bool):
        resolved_page = page
    resolved_score = 0.0
    if isinstance(score, (int, float)) and not isinstance(score, bool):
        resolved_score = round(float(score), 6)
    return {
        "doc_id": resolved_id,
        "source": src,
        "title": resolved_title,
        "page": resolved_page,
        "score": resolved_score,
        "snippet": make_snippet(full_text),
        "text": full_text,
        "metadata_fallback": bool(used_fallback),
    }


def _first_number(raw: Mapping[str, Any], keys: Sequence[str]) -> float | None:
    for key in keys:
        value = raw.get(key)
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return float(value)
    return None


def normalize_hit(
    raw: Any,
    *,
    source: str | None = None,
    score: float | None = None,
) -> dict[str, Any] | None:
    """把 Milvus 命中/字典/纯文本规范化为结构化命中；无文本返回 None。"""
    if isinstance(raw, str):
        if not raw.strip():
            return None
        src = source or infer_source(raw)
        return make_hit(src, raw, score=score)
    if not isinstance(raw, Mapping):
        return None

    entity = raw.get("entity") if isinstance(raw.get("entity"), Mapping) else raw
    assert isinstance(entity, Mapping)
    text = entity.get("text") or raw.get("text") or ""
    if not isinstance(text, str) or not text.strip():
        return None

    raw_source = entity.get("source") or raw.get("source") or source
    src = str(raw_source) if isinstance(raw_source, str) and raw_source in SOURCE_LABELS else infer_source(text)
    raw_doc_id = entity.get("doc_id") or raw.get("doc_id")
    raw_title = entity.get("title") or raw.get("title")
    raw_page = entity.get("page") if entity.get("page") is not None else raw.get("page")
    page = raw_page if isinstance(raw_page, int) and not isinstance(raw_page, bool) else None
    raw_score = score
    if raw_score is None:
        raw_score = _first_number(raw, ("score", "distance", "similarity"))
    if raw_score is None:
        raw_score = _first_number(entity, ("score", "distance", "similarity"))

    doc_id = str(raw_doc_id) if isinstance(raw_doc_id, str) and raw_doc_id.strip() else None
    title = str(raw_title) if isinstance(raw_title, str) and raw_title.strip() else None
    return make_hit(
        src,
        text,
        doc_id=doc_id,
        title=title,
        page=page,
        score=raw_score,
        metadata_fallback=not bool(doc_id and title),
    )


def fault_code_hit(
    brand: str,
    category: str,
    code: str,
    code_info: Mapping[str, Any],
    *,
    score: float = 1.0,
) -> dict[str, Any]:
    """把确定性故障码查表结果转成与 RAG 命中同构的来源对象。"""
    cat_cn = "冰箱" if category == "refrigerator" else category
    meaning = str(code_info.get("meaning", ""))
    level = str(code_info.get("level", ""))
    code_norm = (code or "").strip().upper()
    text = f"故障码 {code_norm} 查表结果：{meaning}；安全等级 {level}。"
    return make_hit(
        "fault_code",
        text,
        doc_id=f"fault_code:{cat_cn}:{brand}:{code_norm}",
        title=f"{brand}{cat_cn} 故障码 {code_norm}",
        page=None,
        score=score,
        metadata_fallback=False,
    )


def assign_citations(hits: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """按证据顺序分配 `[1]`、`[2]` 引用编号（按 doc_id 去重）。"""
    citations: list[dict[str, Any]] = []
    seen: set[str] = set()
    for hit in hits:
        doc_id = str(hit.get("doc_id") or "")
        if not doc_id or doc_id in seen:
            continue
        seen.add(doc_id)
        index = len(citations) + 1
        page = hit.get("page")
        citations.append(
            {
                "index": index,
                "marker": f"[{index}]",
                "doc_id": doc_id,
                "source": str(hit.get("source") or "manual"),
                "source_label": SOURCE_LABELS.get(str(hit.get("source") or "manual"), "资料"),
                "title": str(hit.get("title") or doc_id),
                "page": page if isinstance(page, int) and not isinstance(page, bool) else None,
                "score": hit.get("score") if isinstance(hit.get("score"), (int, float)) else 0.0,
                "snippet": str(hit.get("snippet") or ""),
                "used": True,
            }
        )
    return citations


def finalize_diagnosis(
    diagnosis: str | None,
    citations: Sequence[Mapping[str, Any]],
    evidence_count: int,
) -> tuple[str | None, str]:
    """把引用编号与无证据策略落到最终响应文本。

    - 有证据且有引用：`evidence_status="supported"`，在诊断文本末尾追加 `[1] [2]` 编号；
    - 无证据/无引用：`evidence_status="insufficient"`，不伪造引用，追加保守提示；
    - 不修改图谱内部 diagnosis，避免影响 grounding/safety prompt 与离线 replay fixture。
    """
    text = (diagnosis or "").strip()
    if evidence_count <= 0 or not citations:
        if not text:
            return INSUFFICIENT_DIAGNOSIS, "insufficient"
        if "现有资料不足" not in text:
            text = f"{text} {INSUFFICIENT_NOTE}"
        return text, "insufficient"
    markers = [str(c.get("marker")) for c in citations if isinstance(c.get("marker"), str)]
    to_add = [m for m in markers if m and m not in text]
    if text and to_add:
        text = f"{text} {' '.join(to_add)}"
    return text or None, "supported"
