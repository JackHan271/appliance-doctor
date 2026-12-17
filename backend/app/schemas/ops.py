"""健康检查、指标、运维与工具接口的响应模型。"""
from typing import Any

from pydantic import BaseModel, ConfigDict, Field


class HealthResponse(BaseModel):
    status: str


class MetricsResponse(BaseModel):
    model_config = ConfigDict(extra="allow")

    cache: dict[str, Any]
    vectordb: dict[str, Any]


class ServiceHealthResponse(BaseModel):
    model_config = ConfigDict(extra="allow")

    ok: bool
    vectordb: dict[str, Any]
    database: dict[str, Any]


class ReindexResponse(BaseModel):
    model_config = ConfigDict(extra="allow")

    ok: bool
    message: str


class IndexSwitchRequest(BaseModel):
    version: str = Field(min_length=1, max_length=128)
    force: bool = False


class IndexStatusResponse(BaseModel):
    model_config = ConfigDict(extra="allow")

    active_version: str | None = None
    previous_version: str | None = None
    active_collections: dict[str, str]
    using_legacy_collections: bool
    versions: list[dict[str, Any]]


class IndexActionResponse(BaseModel):
    model_config = ConfigDict(extra="allow")

    active_version: str
    previous_version: str | None = None
    forced: bool = False
    evaluation: dict[str, Any] | None = None


class FaultCodeResponse(BaseModel):
    model_config = ConfigDict(extra="allow")

    found: bool
