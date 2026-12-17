from __future__ import annotations

from collections.abc import Generator, Iterator
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from app.api.deps import get_db
from app.config import settings
from app.core.errors import ErrorCode
from app.db import Base
from app.main import app as main_app
from app.main import create_app

REPO_ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    """离线 TestClient：用内存 SQLite 覆盖 get_db，不触发 lifespan/真实外部服务。"""
    monkeypatch.setattr(settings, "jwt_secret", "test-secret-key-at-least-32-bytes-long")
    monkeypatch.setattr(settings, "admin_api_key", "test-admin-key")
    monkeypatch.setattr(settings, "mcp_api_key", "test-mcp-key")
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    testing_session_local = sessionmaker(bind=engine, autoflush=False)

    app = create_app()

    def override_get_db() -> Generator[Session, None, None]:
        db = testing_session_local()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = override_get_db
    test_client = TestClient(app)
    try:
        yield test_client
    finally:
        test_client.close()
        app.dependency_overrides.clear()
        Base.metadata.drop_all(engine)
        engine.dispose()


def _auth_headers(client: TestClient) -> dict[str, str]:
    """为测试客户端领取一个游客 JWT，返回 Authorization 请求头。"""
    response = client.post("/api/auth/guest")
    assert response.status_code == 200
    body = response.json()
    assert body["token_type"] == "bearer"
    assert body["access_token"] and body["user_id"]
    return {"Authorization": f"Bearer {body['access_token']}"}


def _error_assert(response, status_code: int, code: str) -> dict:
    assert response.status_code == status_code
    body = response.json()
    assert body["code"] == code
    assert body["message"]
    assert body["request_id"]
    assert response.headers["X-Request-ID"] == body["request_id"]
    return body


def test_health_echoes_request_id(client: TestClient) -> None:
    response = client.get("/health", headers={"X-Request-ID": "req-test-123"})
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}
    assert response.headers["X-Request-ID"] == "req-test-123"


def test_invalid_diagnose_request_returns_unified_422(client: TestClient) -> None:
    headers = _auth_headers(client)
    response = client.post("/api/diagnose", json={"brand": "海尔"}, headers=headers)
    body = _error_assert(response, 422, ErrorCode.VALIDATION_ERROR)
    assert body["details"]
    assert any("symptom" in detail["msg"] or "image_base64" in detail["msg"] for detail in body["details"])

    resume_without_thread = client.post("/api/diagnose", json={"answer": "有"}, headers=headers)
    _error_assert(resume_without_thread, 422, ErrorCode.VALIDATION_ERROR)


def test_unknown_route_and_method_not_allowed_use_unified_error(client: TestClient) -> None:
    _error_assert(client.get("/api/not-exists"), 404, ErrorCode.NOT_FOUND)
    _error_assert(client.get("/api/admin/reindex"), 405, ErrorCode.METHOD_NOT_ALLOWED)


def test_unhandled_exception_returns_generic_500_without_traceback() -> None:
    app: FastAPI = create_app()

    @app.get("/__boom")
    def boom() -> None:
        raise RuntimeError("secret stack detail")

    test_client = TestClient(app, raise_server_exceptions=False)
    try:
        response = test_client.get("/__boom", headers={"X-Request-ID": "req-boom"})
    finally:
        test_client.close()

    body = _error_assert(response, 500, ErrorCode.INTERNAL_ERROR)
    assert body["request_id"] == "req-boom"
    assert body["message"] == "服务器内部错误"
    assert "secret stack detail" not in response.text
    assert "Traceback" not in response.text


def test_diagnose_valid_payload_keeps_legacy_response_shape(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured: dict = {}

    def fake_run_diagnosis(payload: dict) -> dict:
        captured.update(payload)
        return {
            "status": "need_info",
            "thread_id": "thread-1",
            "question": "屏幕上有故障码吗？",
            "trace": {
                "trace_id": "trace-1",
                "total_ms": 12.5,
                "total_tokens": 100,
                "llm_calls": 1,
                "cache_hits": 0,
                "cost_yuan": 0.001,
            },
        }

    monkeypatch.setattr("app.api.routes.diagnose.run_diagnosis", fake_run_diagnosis)
    headers = _auth_headers(client)
    response = client.post(
        "/api/diagnose",
        json={"brand": "海尔", "category": "refrigerator", "symptom": "冷藏室不制冷", "user_id": "spoofed"},
        headers=headers,
    )
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "need_info"
    assert body["thread_id"] == "thread-1"
    assert body["question"] == "屏幕上有故障码吗？"
    assert "diagnosis" not in body  # exclude_unset 保持 need_info 旧响应没有多余 null 字段
    assert "spans" not in body["trace"]
    assert captured["brand"] == "海尔"
    assert captured["max_turns"] == 3
    assert captured["debug"] is False
    # 请求体伪造的 user_id 被忽略，实际使用 token 派生身份
    assert captured["user_id"] != "spoofed"
    assert len(captured["user_id"]) >= 32


def test_appliance_crud_validation_and_pagination(client: TestClient) -> None:
    headers = _auth_headers(client)
    _error_assert(
        client.post("/api/appliances", json={"model": "BCD-1"}, headers=headers),
        422,
        ErrorCode.VALIDATION_ERROR,
    )
    _error_assert(client.get("/api/appliances?limit=0", headers=headers), 422, ErrorCode.VALIDATION_ERROR)

    created = client.post(
        "/api/appliances",
        json={"brand": "海尔", "model": "BCD-470", "date": "2024-01-01", "warranty": "整机 1 年"},
        headers=headers,
    )
    assert created.status_code == 200
    body = created.json()
    assert body == {
        "id": body["id"],
        "brand": "海尔",
        "model": "BCD-470",
        "category": "冰箱",
        "category_en": "refrigerator",
        "date": "2024-01-01",
        "warranty": "整机 1 年",
    }

    second = client.post("/api/appliances", json={"brand": "美的", "model": "M-1"}, headers=headers)
    assert second.status_code == 200

    listed = client.get("/api/appliances", headers=headers)
    assert listed.status_code == 200
    assert [item["brand"] for item in listed.json()] == ["海尔", "美的"]

    paged = client.get("/api/appliances", params={"limit": 1, "offset": 1}, headers=headers)
    assert paged.status_code == 200
    assert [item["brand"] for item in paged.json()] == ["美的"]

    deleted = client.delete(f"/api/appliances/{body['id']}", headers=headers)
    assert deleted.status_code == 200
    assert deleted.json() == {"ok": True}
    remaining = client.get("/api/appliances", headers=headers)
    assert [item["brand"] for item in remaining.json()] == ["美的"]


def test_history_crud_and_validation(client: TestClient) -> None:
    headers = _auth_headers(client)
    _error_assert(
        client.post("/api/history", json={"brand": "海尔", "level": "purple"}, headers=headers),
        422,
        ErrorCode.VALIDATION_ERROR,
    )

    appliance = client.post(
        "/api/appliances", json={"brand": "海尔", "model": "BCD-1"}, headers=headers
    ).json()
    created = client.post(
        "/api/history",
        json={
            "brand": "海尔",
            "model": "BCD-1",
            "level": "red",
            "issue": "不制冷",
            "detail": "传感器故障，建议联系售后",
            "appliance_id": appliance["id"],
        },
        headers=headers,
    )
    assert created.status_code == 200
    body = created.json()
    assert body["appliance_id"] == appliance["id"]
    assert body["level"] == "red"
    assert body["brand"] == "海尔"
    assert "date" in body

    listed = client.get("/api/history", headers=headers)
    assert listed.status_code == 200
    assert [item["id"] for item in listed.json()] == [body["id"]]

    deleted = client.delete(f"/api/history/{body['id']}", headers=headers)
    assert deleted.status_code == 200
    assert deleted.json() == {"ok": True}

    # 删除家电后历史记录的 appliance_id 置空（SQLite 需开启外键，此处只验证接口形状）
    assert client.get("/api/history", headers=headers).json() == []


def test_memory_endpoints_and_validation(client: TestClient) -> None:
    headers = _auth_headers(client)
    assert client.get("/api/memory", headers=headers).json() == []
    # 客户端传入的 user_id 不再被信任（忽略），清空的是当前 token 用户的记忆
    cleared = client.delete("/api/memory", params={"user_id": "alice"}, headers=headers)
    assert cleared.status_code == 200
    assert cleared.json() == {"ok": True, "deleted": 0}
    _error_assert(client.get("/api/memory?limit=0", headers=headers), 422, ErrorCode.VALIDATION_ERROR)


def test_fault_code_tool_endpoint_and_validation(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "data_dir", REPO_ROOT / "data")
    response = client.get(
        "/api/tools/fault-code",
        params={"brand": "海尔", "category": "refrigerator", "code": "E1"},
    )
    assert response.status_code == 200
    body = response.json()
    assert body["found"] is True
    assert body["brand"] == "海尔"
    assert "meaning" in body

    _error_assert(client.get("/api/tools/fault-code", params={"brand": "海尔"}), 422, ErrorCode.VALIDATION_ERROR)


def test_job_not_found_keeps_legacy_shape(client: TestClient) -> None:
    headers = _auth_headers(client)
    response = client.get("/api/diagnose/job/does-not-exist", headers=headers)
    assert response.status_code == 200
    assert response.json() == {"status": "not_found", "job_id": "does-not-exist"}


def test_app_main_exports_app() -> None:
    assert main_app.title == "Appliance Doctor"


def test_openapi_exposes_request_and_response_schemas(client: TestClient) -> None:
    response = client.get("/openapi.json")
    assert response.status_code == 200
    schema = response.json()

    expected_paths = {
        "/health",
        "/api/auth/guest",
        "/api/tools/fault-code",
        "/api/diagnose",
        "/api/metrics",
        "/api/admin/reindex",
        "/api/health/services",
        "/api/diagnose/submit",
        "/api/diagnose/job/{job_id}",
        "/api/memory",
        "/api/appliances",
        "/api/appliances/{aid}",
        "/api/history",
        "/api/history/{hid}",
    }
    assert expected_paths <= set(schema["paths"])

    components = schema["components"]["schemas"]
    for name in (
        "DiagnoseRequest",
        "DiagnoseResponse",
        "JobSubmittedResponse",
        "JobStatusResponse",
        "FaultCodeResponse",
        "ApplianceCreate",
        "ApplianceOut",
        "HistoryCreate",
        "HistoryOut",
        "MemoryItem",
        "ClearMemoryResponse",
        "GuestTokenResponse",
    ):
        assert name in components, name

    diagnose_post = schema["paths"]["/api/diagnose"]["post"]
    body_ref = diagnose_post["requestBody"]["content"]["application/json"]["schema"]["$ref"]
    assert body_ref.endswith("/DiagnoseRequest")
    response_ref = diagnose_post["responses"]["200"]["content"]["application/json"]["schema"]["$ref"]
    assert response_ref.endswith("/DiagnoseResponse")
    assert "thread_id" in components["DiagnoseRequest"]["properties"]
    assert "answer" in components["DiagnoseRequest"]["properties"]
    assert "max_turns" in components["DiagnoseRequest"]["properties"]
    assert "trace" in components["DiagnoseResponse"]["properties"]
