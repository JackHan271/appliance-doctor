"""鉴权接口模型。"""
from pydantic import BaseModel


class GuestTokenResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"
    expires_in: int
    user_id: str
