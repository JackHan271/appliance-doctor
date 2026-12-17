"""产品反馈、bad case 审核、人工售后与业务指标接口模型（P1-B07）。"""
from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

FEEDBACK_RATINGS: tuple[str, ...] = ("resolved", "unresolved")
LEVELS: tuple[str, ...] = ("green", "yellow", "red")
BAD_CASE_STATUSES: tuple[str, ...] = ("pending", "approved", "rejected")
ESCALATION_STATUSES: tuple[str, ...] = ("pending_manual", "in_progress", "closed")
ESCALATION_TERMINAL_STATUSES: tuple[str, ...] = ("closed",)
BAD_CASE_EXPORT_SCHEMA_VERSION = 1

FeedbackRating = Literal["resolved", "unresolved"]
SafetyLevelValue = Literal["green", "yellow", "red"]
BadCaseStatus = Literal["pending", "approved", "rejected"]
ReviewAction = Literal["approve", "reject"]
EscalationStatus = Literal["pending_manual", "in_progress", "closed"]


def _clean_text(value: str) -> str:
    return value.strip()


class FeedbackCreate(BaseModel):
    """用户对一次诊断结果的反馈；前端可从 done 事件带入 trace_id/run_id 与快照。"""

    model_config = ConfigDict(extra="ignore")

    rating: FeedbackRating
    reason_code: str = Field(default="", max_length=64)
    comment: str = Field(default="", max_length=2000)
    run_id: str | None = Field(default=None, max_length=128)
    trace_id: str | None = Field(default=None, max_length=128)
    thread_id: str | None = Field(default=None, max_length=128)
    safety_level: str = Field(default="", max_length=32)
    evidence_status: str = Field(default="", max_length=32)
    symptom: str = Field(default="", max_length=12000)
    diagnosis: str = Field(default="", max_length=12000)
    brand: str = Field(default="", max_length=100)
    category: str = Field(default="refrigerator", max_length=64)
    model: str = Field(default="", max_length=128)
    fault_code: str = Field(default="", max_length=64)
    prompt_version: str | None = Field(default=None, max_length=128)
    model_version: str | None = Field(default=None, max_length=128)
    dataset_version: str | None = Field(default=None, max_length=128)

    @field_validator("safety_level")
    @classmethod
    def _validate_level(cls, value: str) -> str:
        cleaned = value.strip().lower()
        if cleaned and cleaned not in LEVELS:
            raise ValueError("safety_level 只能是 green/yellow/red 或空")
        return cleaned

    @field_validator("reason_code", "comment", "evidence_status", "symptom", "diagnosis", "brand", "category", "model", "fault_code")
    @classmethod
    def _strip_strings(cls, value: str) -> str:
        return _clean_text(value)

    @field_validator("run_id", "trace_id", "thread_id", "prompt_version", "model_version", "dataset_version")
    @classmethod
    def _strip_optional(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        return cleaned or None


class FeedbackReceipt(BaseModel):
    model_config = ConfigDict(extra="allow")

    feedback_id: int
    rating: str
    bad_case_id: int | None = None
    bad_case_status: str | None = None
    created_at: str | None = None


class FeedbackItem(BaseModel):
    model_config = ConfigDict(extra="allow")

    id: int
    user_id: str | None = None
    run_id: str | None = None
    trace_id: str | None = None
    thread_id: str | None = None
    rating: str
    reason_code: str = ""
    comment: str = ""
    safety_level: str = ""
    evidence_status: str = ""
    symptom: str = ""
    diagnosis: str = ""
    brand: str = ""
    category: str = "refrigerator"
    model: str = ""
    fault_code: str = ""
    created_at: str | None = None


class EscalationCreate(BaseModel):
    model_config = ConfigDict(extra="ignore")

    run_id: str | None = Field(default=None, max_length=128)
    trace_id: str | None = Field(default=None, max_length=128)
    thread_id: str | None = Field(default=None, max_length=128)
    reason: str = Field(default="", max_length=2000)
    safety_level: str = Field(default="", max_length=32)
    evidence_status: str = Field(default="", max_length=32)

    @field_validator("safety_level")
    @classmethod
    def _validate_level(cls, value: str) -> str:
        cleaned = value.strip().lower()
        if cleaned and cleaned not in LEVELS:
            raise ValueError("safety_level 只能是 green/yellow/red 或空")
        return cleaned

    @field_validator("reason", "evidence_status")
    @classmethod
    def _strip_strings(cls, value: str) -> str:
        return _clean_text(value)

    @field_validator("run_id", "trace_id", "thread_id")
    @classmethod
    def _strip_optional(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        return cleaned or None


class EscalationReceipt(BaseModel):
    model_config = ConfigDict(extra="allow")

    escalation_id: int
    status: str
    created_at: str | None = None


class EscalationOut(BaseModel):
    model_config = ConfigDict(extra="allow")

    id: int
    user_id: str | None = None
    run_id: str | None = None
    trace_id: str | None = None
    thread_id: str | None = None
    reason: str = ""
    safety_level: str = ""
    evidence_status: str = ""
    status: str
    created_at: str | None = None
    updated_at: str | None = None


class EscalationStatusUpdate(BaseModel):
    model_config = ConfigDict(extra="ignore")

    status: EscalationStatus


class BadCaseOut(BaseModel):
    model_config = ConfigDict(extra="allow")

    id: int
    feedback_id: int | None = None
    user_id: str | None = None
    trace_id: str | None = None
    run_id: str | None = None
    prompt_version: str | None = None
    model_version: str | None = None
    dataset_version: str | None = None
    symptom: str = ""
    diagnosis: str = ""
    brand: str = ""
    category: str = "refrigerator"
    model: str = ""
    fault_code: str = ""
    expected_level: str | None = None
    expected_keywords: list[str] = Field(default_factory=list)
    status: str
    review_note: str = ""
    reviewed_at: str | None = None
    exported_case_id: str | None = None
    created_at: str | None = None


class BadCaseReviewRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")

    action: ReviewAction
    expected_level: SafetyLevelValue | None = None
    expected_keywords: list[str] = Field(default_factory=list, max_length=20)
    review_note: str = Field(default="", max_length=2000)
    # 审核人可在快照缺失时补充/修正用例字段（不传则沿用候选快照）
    brand: str | None = Field(default=None, max_length=100)
    category: str | None = Field(default=None, max_length=64)
    fault_code: str | None = Field(default=None, max_length=64)

    @field_validator("review_note")
    @classmethod
    def _strip_note(cls, value: str) -> str:
        return value.strip()

    @field_validator("expected_keywords")
    @classmethod
    def _clean_keywords(cls, value: list[str]) -> list[str]:
        cleaned: list[str] = []
        for raw in value:
            item = str(raw).strip()
            if item and item not in cleaned:
                cleaned.append(item)
        return cleaned[:20]

    @field_validator("brand", "category", "fault_code")
    @classmethod
    def _strip_optional_fields(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        return cleaned or None


class BadCaseListResponse(BaseModel):
    items: list[BadCaseOut]
    total: int
    limit: int
    offset: int


class BadCaseReviewResponse(BaseModel):
    bad_case: BadCaseOut
    exported_case_id: str | None = None
    export_path: str | None = None


class EscalationListResponse(BaseModel):
    items: list[EscalationOut]
    total: int
    limit: int
    offset: int


class BusinessMetricsResponse(BaseModel):
    model_config = ConfigDict(extra="allow")

    feedback_total: int
    resolved_count: int
    unresolved_count: int
    self_repair_resolution_rate: float
    manual_escalation_count: int
    manual_escalation_rate: float
    escalation_accuracy: float
    bad_case_pending: int
    bad_case_approved: int
    bad_case_rejected: int
    bad_case_approval_rate: float
    formulas: dict[str, str]
