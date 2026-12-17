"""鉴权：JWT 游客身份 + 管理员 API Key 校验。

设计要点：
- 项目定位为演示/个人项目，不做用户名密码体系；`POST /api/auth/guest` 签发
  带随机 `user_id` 的短 JWT（HS256），后续请求由 token 派生用户身份。
- `JWT_SECRET` / `ADMIN_API_KEY` 只从环境变量读取，不提供硬编码默认值；
  未配置时对应入口 fail-closed（503），避免带着空密钥上线。
- 管理接口使用 `X-Admin-Key` + 常量时间比较，防止时序侧信道。
"""
from __future__ import annotations

import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import jwt
from fastapi import Depends, Header
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from ..config import settings
from .errors import AppError, ErrorCode

ALGORITHM = "HS256"
_bearer_scheme = HTTPBearer(auto_error=False)


@dataclass(frozen=True)
class CurrentUser:
    """从已校验 JWT 中解析出的当前用户。"""

    user_id: str
    role: str = "guest"


def _jwt_secret() -> str:
    secret = settings.jwt_secret
    if not secret:
        raise AppError(
            "鉴权服务未配置 JWT_SECRET",
            status_code=503,
            code=ErrorCode.SERVICE_UNAVAILABLE,
        )
    return secret


def create_guest_token(user_id: str | None = None) -> tuple[str, str, int]:
    """签发游客 JWT，返回 (access_token, user_id, expires_in_seconds)。"""
    secret = _jwt_secret()
    uid = user_id or str(uuid4())
    ttl = max(60, int(settings.jwt_expire_seconds))
    now = datetime.now(timezone.utc)
    payload = {
        "sub": uid,
        "role": "guest",
        "iat": now,
        "exp": now + timedelta(seconds=ttl),
    }
    token = jwt.encode(payload, secret, algorithm=ALGORITHM)
    return token, uid, ttl


def decode_access_token(token: str) -> CurrentUser:
    """校验 token；非法/过期统一抛 401 统一错误。"""
    secret = _jwt_secret()
    try:
        payload = jwt.decode(
            token,
            secret,
            algorithms=[ALGORITHM],
            options={"require": ["exp", "iat", "sub"]},
        )
    except jwt.PyJWTError as exc:
        raise AppError(
            "无效或过期的访问令牌",
            status_code=401,
            code=ErrorCode.UNAUTHORIZED,
        ) from exc

    sub = payload.get("sub")
    if not isinstance(sub, str) or not sub.strip():
        raise AppError("无效或过期的访问令牌", status_code=401, code=ErrorCode.UNAUTHORIZED)
    role = payload.get("role")
    return CurrentUser(user_id=sub, role=role if isinstance(role, str) else "guest")


def get_current_user(
    credentials: HTTPAuthorizationCredentials | None = Depends(_bearer_scheme),
) -> CurrentUser:
    """FastAPI 依赖：从 Authorization: Bearer <JWT> 解析当前用户。"""
    if (
        credentials is None
        or not credentials.credentials
        or credentials.scheme.lower() != "bearer"
    ):
        raise AppError("缺少访问令牌", status_code=401, code=ErrorCode.UNAUTHORIZED)
    return decode_access_token(credentials.credentials)


def require_admin(
    x_admin_key: str | None = Header(default=None, alias="X-Admin-Key"),
) -> None:
    """FastAPI 依赖：管理接口要求 X-Admin-Key 与 ADMIN_API_KEY 一致。"""
    expected = settings.admin_api_key
    if not expected:
        raise AppError(
            "管理接口未配置 ADMIN_API_KEY",
            status_code=503,
            code=ErrorCode.SERVICE_UNAVAILABLE,
        )
    if not x_admin_key or not secrets.compare_digest(
        x_admin_key.encode("utf-8"), expected.encode("utf-8")
    ):
        raise AppError("管理员凭证无效", status_code=401, code=ErrorCode.UNAUTHORIZED)
