"""维修历史接口模型。"""
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator


class HistoryCreate(BaseModel):
    model_config = ConfigDict(extra="ignore")

    brand: str = Field(min_length=1, max_length=100)
    model: str = Field(default="", max_length=100)
    level: Literal["green", "yellow", "red"] = "yellow"
    issue: str = Field(default="", max_length=300)
    detail: str = Field(default="", max_length=5000)
    appliance_id: int | None = Field(default=None, ge=1)
    # 引用来源从诊断回复迁移到维修历史详情中保存（压缩后的结构化引用）
    citations: list[dict[str, Any]] = Field(default_factory=list)

    @field_validator("brand")
    @classmethod
    def _brand_not_blank(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("不能为空")
        return value


class HistoryOut(BaseModel):
    model_config = ConfigDict(extra="allow")

    id: int
    brand: str
    model: str
    level: str
    issue: str
    detail: str
    appliance_id: int | None
    date: str
