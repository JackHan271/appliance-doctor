"""通用响应模型。"""
from pydantic import BaseModel, ConfigDict


class DeleteResponse(BaseModel):
    model_config = ConfigDict(extra="allow")

    ok: bool


class ErrorResponse(BaseModel):
    model_config = ConfigDict(extra="allow")

    code: str
    message: str
    request_id: str
    details: object | None = None
