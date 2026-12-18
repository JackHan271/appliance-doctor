"""LLM 结构化输出的 Pydantic Schema（P0-B07）。

所有会进入安全判定或证据判定的模型输出都必须先过这里；校验失败时由调用方
按 fail-closed（安全方向）处理，而不是把非法等级/空结果放行。
"""
from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

SafetyLevel = Literal["green", "yellow", "red"]


class ClarifyQuestion(BaseModel):
    """反问追问项：一个问题 + 可直接点选的回复选项。"""

    model_config = ConfigDict(extra="ignore")

    text: str = Field(min_length=1)
    options: list[str] = Field(default_factory=list)


class DiagnosisOutput(BaseModel):
    """诊断 Agent 的结构化输出。"""

    model_config = ConfigDict(extra="ignore")

    hypotheses: list[str] = Field(default_factory=list)
    need_more_info: bool = False
    question: str | None = None
    # 多问题反问：question 保留兼容概述，questions 用于逐个问题 + 选项展示
    questions: list[ClarifyQuestion] = Field(default_factory=list)
    diagnosis: str | None = None
    safety_level: SafetyLevel


class GroundingOutput(BaseModel):
    """证据核验 Agent 的结构化输出。"""

    model_config = ConfigDict(extra="ignore")

    grounded: bool
    notes: str = ""


class SafetyReviewOutput(BaseModel):
    """安全审查 Agent 的结构化输出。"""

    model_config = ConfigDict(extra="ignore")

    safety_level: SafetyLevel
    safety_check: str = Field(min_length=1)


class MemoryItem(BaseModel):
    """长期记忆抽取的单条结构化记忆。"""

    model_config = ConfigDict(extra="ignore")

    key: str = Field(min_length=1, max_length=100)
    value: str = Field(min_length=1, max_length=500)
    category: Literal["preference", "fact", "conclusion"] = "fact"


class MemoryExtraction(BaseModel):
    """记忆抽取输出（兼容 {"items": [...]} 包法）。"""

    model_config = ConfigDict(extra="ignore")

    items: list[MemoryItem] = Field(default_factory=list)
