"""游客身份签发路由。"""
from fastapi import APIRouter

from ...core.security import create_guest_token
from ...schemas.auth import GuestTokenResponse

router = APIRouter(tags=["auth"])


@router.post("/api/auth/guest", response_model=GuestTokenResponse)
def guest_token() -> dict:
    """签发游客 JWT（无需用户名密码）；后续请求带 Authorization: Bearer <token>。"""
    token, user_id, expires_in = create_guest_token()
    return {
        "access_token": token,
        "token_type": "bearer",
        "expires_in": expires_in,
        "user_id": user_id,
    }
