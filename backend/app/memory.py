# -*- coding: utf-8 -*-
"""分层记忆体系（长期记忆层）。

【三层记忆的分工】
  1. **短期记忆**：当前会话的问答历史，存 LangGraph 图状态（`graph/state.py` 的 history）。
  2. **会话级摘要**：早期对话折叠成的滚动摘要（见 `context.py` 的 compact），缓解窗口压力。
  3. **长期记忆**：跨会话持久化的用户信息，存 PostgreSQL，**会话开始时按需注入**、**结束时提取写入**。

【长期记忆的设计取舍（设计要点）】
- **存什么**：只存"会影响未来交互"的稳定信息——家电品牌/型号、表达偏好、
  已确认的结论。不存寒暄、一次性症状描述、中间推理。
- **怎么存**：**结构化 key-value + 分类**，而不是塞整段对话。
  理由：整段对话既冗余又难更新；结构化字段能精确读写、能按 key 覆盖旧值。
- **什么时候写**：会话**结束**时一次性提取，而不是每轮都写——省调用、避免碎片化。
- **冲突怎么处理**：同 key 覆盖并刷新时间戳，这就是最朴素的"记忆更新"；
  需要保留历史时可在表里加软删除或版本字段。
- **为什么不用向量库**：用户偏好这类信息量小、要精确读写，
  结构化库更合适；向量检索适合"模糊语义召回"，两者互补而非替代。
"""
from __future__ import annotations

import json
from typing import Any

from pydantic import ValidationError

from .config import settings
from .llm import chat
from .observability import span
from .prompts import get_prompt, get_prompt_text
from .safety.guard import redact_pii
from .safety.schemas import MemoryItem

EXTRACT_SYSTEM = get_prompt_text("memory_extract", "v1")

# category → 渲染时用的标签
_CAT_LABEL = {"preference": "偏好", "fact": "事实", "conclusion": "结论"}


# ---------------------------------------------------------------- 读写（DB）
# 实际读写逻辑在 services/memory.py（规范化/去重/PII 过滤/upsert/TTL/淘汰）；
# 这里保留既有公共函数签名，供诊断图/旧调用方兼容，并保持“记忆失败不拖垮主流程”。
def load_memories(user_id: str, limit: int = 20) -> list[dict]:
    """读取某用户的长期记忆（自动过滤过期项）。失败返回空列表。"""
    try:
        from .db import SessionLocal
        from .services import memory as memory_service

        db = SessionLocal()
        try:
            return memory_service.list_items(db, user_id, limit=limit)
        finally:
            db.close()
    except Exception:
        return []


def save_memories(user_id: str, items: list[dict]) -> int:
    """按 key upsert（规范化/去重/PII 拒收/限流淘汰）。返回实际写入条数。"""
    if not user_id or not items:
        return 0
    try:
        from .db import SessionLocal
        from .services import memory as memory_service

        db = SessionLocal()
        try:
            saved, _ = memory_service.apply_items(db, user_id, items)
            return saved
        finally:
            db.close()
    except Exception:
        return 0


def cleanup_expired_memories(user_id: str | None = None) -> int:
    """清理过期长期记忆（可供定时任务调用）；失败静默返回 0。"""
    try:
        from .db import SessionLocal
        from .services import memory as memory_service

        db = SessionLocal()
        try:
            return memory_service.cleanup_expired(db, user_id=user_id)
        finally:
            db.close()
    except Exception:
        return 0


# ---------------------------------------------------------------- 渲染与提取
def render_memories(memories: list[dict]) -> str:
    """把长期记忆渲染成可注入提示词的文本。无记忆时返回空串。"""
    if not memories:
        return ""
    lines = ["【用户长期记忆（来自以往会话）】"]
    for m in memories:
        label = _CAT_LABEL.get(m.get("category", ""), "信息")
        lines.append(f"- [{label}] {m.get('key')}：{m.get('value')}")
    return "\n".join(lines) + "\n"


def _parse_memory_payload(raw: str) -> tuple[list[Any], list[str]]:
    """解析记忆抽取输出：兼容 JSON 数组与 {"items": [...]} 包法。"""
    text = (raw or "").strip()
    if text.startswith("```"):
        text = text.strip("`")
        if text.startswith("json"):
            text = text[4:]
    payload: Any = None
    try:
        payload = json.loads(text)
    except json.JSONDecodeError:
        # 容错：从文本中截取第一个 [ 或 { 到最后一个 ] 或 }
        for left, right in (("[", "]"), ("{", "}")):
            start, end = text.find(left), text.rfind(right)
            if start != -1 and end > start:
                try:
                    payload = json.loads(text[start : end + 1])
                    break
                except json.JSONDecodeError:
                    continue
    if isinstance(payload, dict):
        raw_items = None
        # 兼容模型返回的常见包法（items 为主；content 等用于兼容部分模型在
        # JSON Object 模式下把数组再包一层对象的行为）
        for key in ("items", "content", "data", "results", "memories"):
            value = payload.get(key)
            if isinstance(value, list):
                raw_items = value
                break
        if isinstance(raw_items, list):
            items_raw = raw_items
        elif "key" in payload and "value" in payload:
            # 兼容模型返回单条扁平对象（可能带 {"type": "json_object", ...} 多余字段，
            # 由 MemoryItem extra=ignore 过滤）
            items_raw = [payload]
        else:
            lists = [value for value in payload.values() if isinstance(value, list)]
            items_raw = lists[0] if len(lists) == 1 else []
    elif isinstance(payload, list):
        items_raw = payload
    else:
        items_raw = []
    return items_raw, []


def extract_memories(conversation_text: str) -> list[dict]:
    """用轻量模型从对话里抽取值得长期记住的信息。

    走 task="summarize" 档位（路由到轻模型）——这类提炼任务不需要强模型，省钱。
    P1-B04：提示词走版本注册表；输出逐条过 MemoryItem Schema，非法项过滤并记录。
    """
    if not (conversation_text or "").strip():
        return []
    # PII 脱敏后再进 LLM/span（避免手机号/邮箱/身份证进入 prompt 预览或模型）
    safe_text = redact_pii(conversation_text).text
    prompt_template = get_prompt("memory_extract")
    with span("memory.extract", "llm", input_preview=safe_text[:200]) as s:
        raw = chat(
            safe_text,
            system=prompt_template.text,
            task="summarize",
        )
        items_raw, _ = _parse_memory_payload(raw)
        items: list[dict] = []
        invalid_errors: list[str] = []
        for raw_item in items_raw:
            if not isinstance(raw_item, dict):
                invalid_errors.append("not_object")
                continue
            try:
                item = MemoryItem.model_validate(raw_item)
            except ValidationError as exc:
                first = exc.errors()[0] if exc.errors() else {}
                invalid_errors.append(str(first.get("type") or "invalid"))
                continue
            items.append(item.model_dump())
        # 单次抽取最多接受 N 条，防止模型一次返回大量记忆
        max_items = max(0, int(settings.memory_max_items_per_extraction))
        if max_items and len(items) > max_items:
            items = items[:max_items]
        s.meta["extracted"] = len(items)
        s.meta["invalid_items"] = len(invalid_errors)
        if invalid_errors:
            s.meta["invalid_item_errors"] = invalid_errors[:5]
        s.meta["prompt_version"] = prompt_template.version
    return items


def remember_from_conversation(user_id: str, symptom: str, diagnosis: str,
                               history: list[dict] | None = None) -> int:
    """会话结束时调用：抽取并写入长期记忆。返回写入条数。"""
    if not user_id:
        return 0
    parts = [f"用户症状：{symptom or '（未提供）'}", f"最终诊断：{diagnosis or '（无）'}"]
    for h in history or []:
        parts.append(f"追问：{h.get('q')}\n用户回答：{h.get('a')}")
    items = extract_memories("\n".join(parts))
    n = save_memories(user_id, items)
    return n
