"""LangGraph 诊断状态定义（多轮版）。"""
from typing import TypedDict


class DiagnosisState(TypedDict, total=False):
    brand: str                      # 品牌（海尔/美的/西门子）
    category: str                   # refrigerator（冰箱）
    load_type: str | None           # 历史遗留（洗衣机维度），冰箱不使用
    model: str | None               # 型号（可选）
    symptom: str                    # 用户症状描述
    image_base64: str | None        # 用户上传的图片（base64，不含 data: 前缀）
    media_type: str | None          # 图片 MIME 类型，如 image/jpeg
    fault_code: str | None          # 机器显示的故障码
    hypotheses: list[str]           # 当前假设
    checked: list[str]              # 已排查项
    diagnosis: str | None           # 诊断结论
    safety_level: str | None        # green / yellow / red
    safety_check: str | None        # 安全审查 Agent 输出
    turn: int                       # 已交互轮数
    # 多轮新增
    need_more_info: bool            # 是否需要向用户补充提问
    question: str | None            # 反问用户的问题（兼容概述）
    questions: list[dict]           # 结构化追问列表 [{"text": "...", "options": ["..."]}]
    user_answer: str | None         # 用户对反问的回答（每次诊断后清空）
    history: list[dict]             # 问答历史 [{"q": "...", "a": "..."}]
    max_turns: int                  # 最大反问轮数
    # 证据核验（Grounding）
    evidence: list[str]             # 本轮检索到的证据片段，供核验节点比对
    evidence_hits: list[dict]       # 结构化来源命中（doc_id/source/title/page/score...）
    citations: list[dict]           # 带编号的引用（marker/doc_id/source/title/page/snippet）
    evidence_status: str            # supported | insufficient
    grounded: bool                  # 诊断结论是否被证据支撑
    grounding_notes: str | None     # 核验意见（指出哪些声称缺证据）
    grounding_retries: int          # 已打回重诊的次数（防止无限循环）
    # 记忆体系
    user_id: str                    # 用户标识（长期记忆的键；不传则不启用长期记忆）
    summary: str                    # 早期对话折叠成的滚动摘要（上下文工程）
    # 安全护栏（P0-B07）
    guardrail_blocked: bool         # 输入命中注入/危险请求，已确定性短路
    guardrail_message: str | None   # 拦截后的安全提示
    schema_failed: bool             # 模型输出未通过 schema 校验，已 fail-closed
    input_triggers: list[str]       # 输入命中规则（注入/危险请求）
    pii_types: list[str]            # 脱敏命中的 PII 类型（不含原文）
    rule_triggers: list[str]        # 确定性安全规则命中原因
    rule_level: str | None          # 规则引擎最低等级
    downgrade_blocked: bool         # 模型/审查出现降级尝试并被拦截
    schema_errors: list[str]        # schema 校验失败摘要
