# -*- coding: utf-8 -*-
"""检索查询扩展工具（同义词/口语扩展 + 条件 Multi-Query）。

两类扩展的分工：
1. 同义词/口语扩展（零 LLM 成本、确定性）：把“不制冷/不凉/温度高”等口语映射为
   多组检索词，与原查询一起分别检索后沿用现有 RRF 融合。
2. Multi-Query + RAG-Fusion（轻量 LLM、按需触发）：先看基础检索 top1 的启发式
   置信度，只有低置信时才让轻量模型生成 2–4 个查询变体，再分别检索并 RRF 融合；
   置信度足够或模型失败时直接返回基础结果，避免无谓的 LLM 延迟与成本。
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Mapping, Sequence

from .json_utils import parse_json

QUERY_EXPANSION_PROMPT_VERSION = "v1"

QUERY_EXPAND_SYSTEM = (
    "你是检索查询扩展助手。用户会给出一个家电故障检索问题，请生成 2-4 个语义相近、"
    "用于召回的改写查询。要求：保留品牌、故障码等关键约束；使用中文；不要编造用户未提供的品牌或故障码；"
    "每个查询简短具体（8-40 字）。只输出 JSON 对象，不要输出其他文字："
    '{"queries": ["改写1", "改写2"]}'
)


@dataclass(frozen=True)
class SynonymGroup:
    id: str
    triggers: tuple[str, ...]
    expansion_terms: tuple[str, ...]


# 口语/同义表达映射：命中任一 trigger 时，把该组规范检索词追加到原查询形成扩展查询。
SYNONYM_GROUPS: tuple[SynonymGroup, ...] = (
    SynonymGroup(
        id="cooling",
        triggers=("不制冷", "不凉", "不冷", "不够冷", "温度高", "温度过高", "制冷差", "制冷不足", "不冻"),
        expansion_terms=("不制冷", "制冷不足", "温度过高", "冷藏室不凉", "冷冻室不冷", "温度设置", "门封", "制冷故障"),
    ),
    SynonymGroup(
        id="water",
        triggers=("积水", "漏水", "渗水", "滴水", "排水不畅", "化霜水"),
        expansion_terms=("积水", "漏水", "排水孔", "排水管", "堵塞", "化霜水", "清理"),
    ),
    SynonymGroup(
        id="noise",
        triggers=("异响", "噪音", "噪声", "响声", "嗡嗡", "咔哒", "震动", "振动"),
        expansion_terms=("异响", "噪音", "嗡嗡", "压缩机", "风扇", "共振", "放置不平"),
    ),
    SynonymGroup(
        id="power",
        triggers=("不通电", "没反应", "不亮", "不开机", "跳闸", "没电"),
        expansion_terms=("不通电", "没反应", "跳闸", "电源", "插座", "漏电保护", "停电"),
    ),
    SynonymGroup(
        id="odor",
        triggers=("异味", "臭味", "有味道", "串味"),
        expansion_terms=("异味", "臭味", "清洁", "霉变", "排水孔", "食物存放"),
    ),
    SynonymGroup(
        id="frost",
        triggers=("结霜", "结冰", "结冻", "冰堵", "化霜"),
        expansion_terms=("结霜", "结冰", "除霜", "化霜", "门封", "温度设置"),
    ),
    SynonymGroup(
        id="door_seal",
        triggers=("门封", "密封不严", "关不严", "漏气"),
        expansion_terms=("门封条", "密封不严", "老化", "清洁", "更换"),
    ),
    SynonymGroup(
        id="outage_food",
        triggers=("停电", "食物变质", "食物安全", "保温"),
        expansion_terms=("停电", "食品安全", "保温", "4小时", "冷冻室", "冷藏室", "丢弃"),
    ),
)


def expand_synonym_queries(query: str, *, max_expansions: int = 2) -> list[str]:
    """按口语/同义词组生成扩展查询（保持原查询在首位，返回新增的扩展 query 列表）。

    不改变原查询；最多返回 max_expansions 条；只追加原查询里尚未出现的规范词，
    避免同组重复触发或把查询无限拉长。
    """
    if not query or max_expansions <= 0:
        return []
    normalized = query.strip()
    if not normalized:
        return []
    lowered = normalized.casefold()
    variants: list[str] = []
    seen = {lowered}
    for group in SYNONYM_GROUPS:
        if len(variants) >= max_expansions:
            break
        if not any(trigger.casefold() in lowered for trigger in group.triggers):
            continue
        # 只追加原查询里尚未出现的同组规范词，避免同义反复与查询无限拉长。
        new_terms = [term for term in group.expansion_terms if term.casefold() not in lowered]
        if not new_terms:
            continue
        expanded = f"{normalized} {' '.join(new_terms)}"
        key = expanded.casefold()
        if key not in seen:
            seen.add(key)
            variants.append(expanded)
    return variants


def _overlap_tokens(text: str) -> set[str]:
    """轻量词面切分：英文/数字按整词，中文按 2-gram（单字序列保留单字）。"""
    text = (text or "").lower()
    tokens: set[str] = set()
    buf: list[str] = []

    def flush_cjk() -> None:
        if not buf:
            return
        seq = "".join(buf)
        if len(seq) == 1:
            tokens.add(seq)
        else:
            tokens.update(seq[i : i + 2] for i in range(len(seq) - 1))
        buf.clear()

    i = 0
    while i < len(text):
        ch = text[i]
        if "一" <= ch <= "鿿":
            buf.append(ch)
            i += 1
            continue
        flush_cjk()
        if ch.isalnum():
            j = i + 1
            while j < len(text) and text[j].isalnum() and not ("一" <= text[j] <= "鿿"):
                j += 1
            token = text[i:j]
            if len(token) >= 2 or token.isdigit():
                tokens.add(token)
            i = j
            continue
        i += 1
    flush_cjk()
    return tokens


def estimate_top1_confidence(query: str, hit: Mapping[str, Any] | None) -> float:
    """启发式 top1 置信度：查询词项在 top1 标题/正文中的覆盖率（0~1）。

    不额外调用模型，仅用于“是否值得触发 Multi-Query”的廉价门控；
    不是校准概率。查询无可用词项时返回 0.0。
    """
    if not hit:
        return 0.0
    q_tokens = _overlap_tokens(query)
    if not q_tokens:
        return 0.0
    doc_text = " ".join(
        str(hit.get(key) or "") for key in ("title", "text", "snippet", "source")
    )
    d_tokens = _overlap_tokens(doc_text)
    matched = len(q_tokens & d_tokens)
    return round(matched / len(q_tokens), 4)


def build_multi_query_prompt(query: str, count: int = 3) -> str:
    return f"【原始问题】{query}\n【需要变体数】{count}\n请按要求只输出 JSON 对象。"


def parse_multi_query_response(raw: str, original: str, *, max_count: int = 3) -> list[str]:
    """解析并校验 LLM 查询扩展结果（兼容 {"queries": [...]} 与裸数组）。"""
    if not raw or not raw.strip():
        return []
    text = raw.strip()
    if text.startswith("```"):
        text = text.strip("`")
        if text.startswith("json"):
            text = text[4:]
        text = text.strip()
    parsed: Any
    try:
        parsed = json.loads(text)
    except (ValueError, TypeError):
        # 模型输出前后可能带杂字：退回对象解析（parse_json 只支持对象）
        parsed = parse_json(raw)
    items: Any = parsed
    if isinstance(parsed, dict):
        items = parsed.get("queries")
    if not isinstance(items, list):
        return []
    original_key = original.strip().casefold()
    out: list[str] = []
    seen = {original_key}
    limit = max(1, min(4, int(max_count)))
    for item in items:
        if not isinstance(item, str):
            continue
        text = " ".join(item.split()).strip()
        if not text or len(text) > 120:
            continue
        key = text.casefold()
        if key in seen:
            continue
        seen.add(key)
        out.append(text)
        if len(out) >= limit:
            break
    return out


def generate_multi_query_variants(query: str, *, count: int = 3) -> list[str]:
    """按需调用轻量 LLM 生成查询变体；任何异常/非法输出均静默降级为空列表。"""
    if not query or count <= 0:
        return []
    try:
        from .llm import chat

        raw = chat(
            build_multi_query_prompt(query, count),
            system=QUERY_EXPAND_SYSTEM,
            temperature=0.2,
            task="query_expand",
            json_mode=True,
        )
        return parse_multi_query_response(raw, query, max_count=count)
    except Exception:
        return []


def dedupe_queries(queries: Sequence[str], existing: Sequence[str] = ()) -> list[str]:
    """按 casefold 去重并保留顺序。"""
    seen = {q.strip().casefold() for q in existing if q and q.strip()}
    out: list[str] = []
    for q in queries:
        text = " ".join(str(q).split()).strip()
        key = text.casefold()
        if not text or key in seen:
            continue
        seen.add(key)
        out.append(text)
    return out
