"""诊断接口的请求/响应模型。"""
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, model_validator


class DiagnoseRequest(BaseModel):
    """支持两种调用形态：

    - 首次诊断：提供 brand +（symptom 或 image_base64），可选 category/model/fault_code 等；
    - 回答追问：提供 thread_id + answer。
    """

    model_config = ConfigDict(extra="ignore")

    thread_id: str | None = Field(default=None, max_length=128)
    answer: str | None = Field(default=None, max_length=8000)

    brand: str | None = Field(default=None, max_length=100)
    category: str | None = Field(default=None, max_length=64)
    load_type: str | None = Field(default=None, max_length=32)
    model: str | None = Field(default=None, max_length=128)
    symptom: str | None = Field(default=None, max_length=8000)
    fault_code: str | None = Field(default=None, max_length=64)
    image_base64: str | None = None
    media_type: str | None = Field(default=None, max_length=64)

    max_turns: int = Field(default=3, ge=1, le=10)
    debug: bool = False

    @model_validator(mode="after")
    def _check_mode(self) -> "DiagnoseRequest":
        if self.answer is not None:
            if not (self.thread_id or "").strip():
                raise ValueError("回答追问时必须提供 thread_id")
            if not self.answer.strip():
                raise ValueError("answer 不能为空")
            return self

        if not (self.brand or "").strip():
            raise ValueError("首次诊断必须提供 brand")
        if not ((self.symptom or "").strip() or (self.image_base64 or "").strip()):
            raise ValueError("首次诊断必须提供 symptom 或 image_base64")
        if self.thread_id is not None and not self.thread_id.strip():
            raise ValueError("thread_id 不能为空字符串")
        return self


class TraceBrief(BaseModel):
    model_config = ConfigDict(extra="allow")

    trace_id: str
    total_ms: float
    total_tokens: int
    llm_calls: int
    cache_hits: int
    cost_yuan: float
    spans: list[dict[str, Any]] | None = None


class DiagnoseResponse(BaseModel):
    model_config = ConfigDict(extra="allow")

    status: str
    thread_id: str
    run_id: str | None = None
    question: Any | None = None
    questions: list[dict[str, Any]] | None = None
    diagnosis: str | None = None
    safety_level: str | None = None
    safety_check: str | None = None
    hypotheses: list[str] | None = None
    turns: int | None = None
    grounded: bool | None = None
    grounding_notes: str | None = None
    evidence_count: int | None = None
    evidence: list[str] | None = None
    citations: list[dict[str, Any]] | None = None
    evidence_status: str | None = None
    handoff_recommended: bool | None = None
    trace: TraceBrief | None = None


class JobSubmittedResponse(BaseModel):
    job_id: str
    status: str
    poll: str


class JobStatusResponse(BaseModel):
    model_config = ConfigDict(extra="allow")

    job_id: str
    status: str
    created: float | None = None
    updated: float | None = None
    attempts: int | None = None
    result: DiagnoseResponse | None = None
    error: str | None = None
    run_id: str | None = None
    cancel_requested: bool | None = None
    finished_at: float | None = None
    dead_lettered: bool | None = None
