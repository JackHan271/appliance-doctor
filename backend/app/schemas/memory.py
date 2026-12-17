"""长期记忆接口模型。"""
from pydantic import BaseModel, ConfigDict


class MemoryItem(BaseModel):
    model_config = ConfigDict(extra="allow")

    id: int | None = None
    key: str
    value: str
    category: str
    updated: str = ""


class ClearMemoryResponse(BaseModel):
    model_config = ConfigDict(extra="allow")

    ok: bool
    deleted: int | None = None
    error: str | None = None


class DeleteMemoryResponse(ClearMemoryResponse):
    """按 key 删除单条长期记忆的响应。"""

    key: str | None = None
