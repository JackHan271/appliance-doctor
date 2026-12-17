from __future__ import annotations

import time
from collections.abc import Generator, Iterator
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool
from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Route

from app.api.deps import get_db
from app.config import settings
from app.core.errors import AppError, ErrorCode
from app.core.security import create_guest_token, decode_access_token
from app.db import Appliance, Base, UserMemory
from app.main import create_app
from app.mcp_server import MCPApiKeyMiddleware
from app.runtime.jobs import get_job_store
from app.services import jobs as jobs_service

JWT_SECRET = "test-secret-key-at-least-32-bytes-long"
ADMIN_KEY = "test-admin-key"
MCP_KEY = "test-mcp-key"


@pytest.fixture
def ctx(
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[tuple[TestClient, sessionmaker[Session]]]:
    """离线环境：内存 SQLite + 测试密钥，不触发 lifespan/真实外部服务。"""
    monkeypatch.setattr(settings, "jwt_secret", JWT_SECRET)
    monkeypatch.setattr(settings, "admin_api_key", ADMIN_KEY)
    monkeypatch.setattr(settings, "mcp_api_key", MCP_KEY)
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    testing_session_local = sessionmaker(bind=engine, autoflush=False)

    app: FastAPI = create_app()

    def override_get_db() -> Generator[Session, None, None]:
        db = testing_session_local()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = override_get_db
    client = TestClient(app)
    try:
        yield client, testing_session_local
    finally:
        client.close()
        app.dependency_overrides.clear()
        jobs_service.reset_jobs_state()
        Base.metadata.drop_all(engine)
        engine.dispose()


def _guest(client: TestClient) -> tuple[str, dict[str, str]]:
    response = client.post("/api/auth/guest")
    assert response.status_code == 200
    body = response.json()
    return body["user_id"], {"Authorization": f"Bearer {body['access_token']}"}


def _assert_error(response: Any, status_code: int, code: str) -> dict:
    assert response.status_code == status_code
    body = response.json()
    assert body["code"] == code
    assert body["message"]
    assert body["request_id"]
    assert response.headers["X-Request-ID"] == body["request_id"]
    return body


def test_guest_token_contract_and_missing_or_invalid_token(ctx: tuple[TestClient, Any]) -> None:
    client, _ = ctx
    response = client.post("/api/auth/guest")
    assert response.status_code == 200
    body = response.json()
    assert set(body) == {"access_token", "token_type", "expires_in", "user_id"}
    assert body["token_type"] == "bearer"
    assert body["expires_in"] > 0
    assert decode_access_token(body["access_token"]).user_id == body["user_id"]

    _assert_error(client.get("/api/appliances"), 401, ErrorCode.UNAUTHORIZED)
    _assert_error(
        client.get("/api/appliances", headers={"Authorization": "Bearer not-a-jwt"}),
        401,
        ErrorCode.UNAUTHORIZED,
    )
    _assert_error(
        client.get("/api/appliances", headers={"Authorization": "Basic abc"}),
        401,
        ErrorCode.UNAUTHORIZED,
    )


def test_auth_config_missing_fails_closed(
    ctx: tuple[TestClient, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    client, _ = ctx
    monkeypatch.setattr(settings, "jwt_secret", "")
    _assert_error(client.post("/api/auth/guest"), 503, ErrorCode.SERVICE_UNAVAILABLE)

    monkeypatch.setattr(settings, "jwt_secret", JWT_SECRET)
    _assert_error(
        client.get("/api/appliances", headers={"Authorization": "Bearer anything"}),
        401,
        ErrorCode.UNAUTHORIZED,
    )
    # 用错误密钥签发的 token 不能被接受
    monkeypatch.setattr(settings, "jwt_secret", "another-secret-key-at-least-32-bytes")
    token, _, _ = create_guest_token()
    monkeypatch.setattr(settings, "jwt_secret", JWT_SECRET)
    with pytest.raises(AppError) as exc_info:
        decode_access_token(token)
    assert exc_info.value.status_code == 401


def test_appliances_and_history_user_isolation(ctx: tuple[TestClient, Any]) -> None:
    client, session_factory = ctx
    user_a, headers_a = _guest(client)
    user_b, headers_b = _guest(client)
    assert user_a != user_b

    created_appliance = client.post(
        "/api/appliances",
        json={"brand": "海尔", "model": "BCD-A"},
        headers=headers_a,
    )
    assert created_appliance.status_code == 200
    appliance_id = created_appliance.json()["id"]

    created_history = client.post(
        "/api/history",
        json={"brand": "海尔", "model": "BCD-A", "level": "red", "appliance_id": appliance_id},
        headers=headers_a,
    )
    assert created_history.status_code == 200
    history_id = created_history.json()["id"]

    # 旧数据 user_id 为 NULL：任何新用户都看不到
    with session_factory() as db:
        db.add(Appliance(user_id=None, brand="旧品牌", model="OLD-1"))
        db.commit()

    assert [item["id"] for item in client.get("/api/appliances", headers=headers_a).json()] == [appliance_id]
    assert client.get("/api/appliances", headers=headers_b).json() == []
    assert client.get("/api/history", headers=headers_b).json() == []

    # 跨用户删除/关联返回 404，且不能影响对方数据
    _assert_error(client.delete(f"/api/appliances/{appliance_id}", headers=headers_b), 404, ErrorCode.NOT_FOUND)
    _assert_error(client.delete(f"/api/history/{history_id}", headers=headers_b), 404, ErrorCode.NOT_FOUND)
    _assert_error(
        client.post(
            "/api/history",
            json={"brand": "美的", "level": "green", "appliance_id": appliance_id},
            headers=headers_b,
        ),
        404,
        ErrorCode.NOT_FOUND,
    )

    assert [item["id"] for item in client.get("/api/appliances", headers=headers_a).json()] == [appliance_id]
    assert [item["id"] for item in client.get("/api/history", headers=headers_a).json()] == [history_id]

    # 本人仍可正常删除
    assert client.delete(f"/api/appliances/{appliance_id}", headers=headers_a).status_code == 200
    assert client.delete(f"/api/history/{history_id}", headers=headers_a).status_code == 200


def test_memory_isolated_and_client_user_id_ignored(ctx: tuple[TestClient, Any]) -> None:
    client, session_factory = ctx
    user_a, headers_a = _guest(client)
    user_b, headers_b = _guest(client)

    with session_factory() as db:
        db.add_all(
            [
                UserMemory(user_id=user_a, key="品牌", value="海尔", category="fact"),
                UserMemory(user_id=user_a, key="偏好", value="步骤简单", category="preference"),
                UserMemory(user_id=user_b, key="品牌", value="美的", category="fact"),
            ]
        )
        db.commit()

    memories_a = client.get("/api/memory", headers=headers_a).json()
    assert {m["value"] for m in memories_a} == {"海尔", "步骤简单"}

    # query 里伪造 user_id 不会切换身份，仍只返回当前 token 用户的记忆
    spoofed = client.get("/api/memory", params={"user_id": user_b}, headers=headers_a).json()
    assert {m["value"] for m in spoofed} == {"海尔", "步骤简单"}

    cleared = client.delete("/api/memory", params={"user_id": user_b}, headers=headers_a)
    assert cleared.status_code == 200
    assert cleared.json() == {"ok": True, "deleted": 2}

    assert client.get("/api/memory", headers=headers_a).json() == []
    memories_b = client.get("/api/memory", headers=headers_b).json()
    assert [m["value"] for m in memories_b] == ["美的"]


def test_admin_reindex_requires_admin_key(
    ctx: tuple[TestClient, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    client, _ = ctx
    monkeypatch.setattr(
        "app.services.ops.refresh_indexes",
        lambda: {"ok": True, "message": "stub refresh"},
    )

    _assert_error(client.post("/api/admin/reindex"), 401, ErrorCode.UNAUTHORIZED)
    _assert_error(
        client.post("/api/admin/reindex", headers={"X-Admin-Key": "wrong-key"}),
        401,
        ErrorCode.UNAUTHORIZED,
    )
    ok = client.post("/api/admin/reindex", headers={"X-Admin-Key": ADMIN_KEY})
    assert ok.status_code == 200
    assert ok.json() == {"ok": True, "message": "stub refresh"}

    monkeypatch.setattr(settings, "admin_api_key", "")
    _assert_error(
        client.post("/api/admin/reindex", headers={"X-Admin-Key": "anything"}),
        503,
        ErrorCode.SERVICE_UNAVAILABLE,
    )


def test_diagnose_uses_token_user_id_and_job_owner_isolation(
    ctx: tuple[TestClient, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    client, _ = ctx
    user_a, headers_a = _guest(client)
    user_b, headers_b = _guest(client)
    captured: dict = {}

    def fake_run_diagnosis(payload: dict) -> dict:
        captured.update(payload)
        return {
            "status": "need_info",
            "thread_id": "thread-1",
            "question": "屏幕上有故障码吗？",
            "trace": None,
        }

    monkeypatch.setattr("app.api.routes.diagnose.run_diagnosis", fake_run_diagnosis)
    response = client.post(
        "/api/diagnose",
        json={"brand": "海尔", "symptom": "不制冷", "user_id": user_b},
        headers=headers_a,
    )
    assert response.status_code == 200
    assert captured["user_id"] == user_a

    get_job_store().create_job(
        {
            "job_id": "job-1",
            "status": "done",
            "created": time.time(),
            "owner_id": user_a,
            "payload": {"brand": "海尔", "symptom": "不制冷"},
            "result": {"status": "done", "thread_id": "thread-1"},
        }
    )
    own = client.get("/api/diagnose/job/job-1", headers=headers_a)
    assert own.status_code == 200
    assert own.json()["job_id"] == "job-1"
    assert "owner_id" not in own.json()

    _assert_error(client.get("/api/diagnose/job/job-1", headers=headers_b), 404, ErrorCode.NOT_FOUND)
    missing = client.get("/api/diagnose/job/does-not-exist", headers=headers_a)
    assert missing.status_code == 200
    assert missing.json() == {"status": "not_found", "job_id": "does-not-exist"}


def test_mcp_http_middleware_requires_api_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "mcp_api_key", MCP_KEY)

    async def ok(_request: Any) -> JSONResponse:
        return JSONResponse({"ok": True})

    inner = Starlette(routes=[Route("/mcp", ok, methods=["POST"])])
    client = TestClient(MCPApiKeyMiddleware(inner))
    try:
        assert client.post("/mcp", json={}).status_code == 401
        assert (
            client.post("/mcp", json={}, headers={"X-API-Key": "wrong"}).status_code == 401
        )
        assert (
            client.post(
                "/mcp", json={}, headers={"Authorization": f"Bearer {MCP_KEY}"}
            ).status_code
            == 200
        )
        assert (
            client.post("/mcp", json={}, headers={"X-API-Key": MCP_KEY}).status_code == 200
        )

        monkeypatch.setattr(settings, "mcp_api_key", "")
        assert (
            client.post("/mcp", json={}, headers={"X-API-Key": "anything"}).status_code == 503
        )
    finally:
        client.close()
