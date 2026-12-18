# -*- coding: utf-8 -*-
"""家电型号目录接口 + 创建家电去品类化（默认冰箱/refrigerator 兼容）测试。"""
from __future__ import annotations

from collections.abc import Generator, Iterator

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from app.api.deps import get_db
from app.config import BASE_DIR, settings
from app.db import Base
from app.main import create_app
from app.services.appliances import list_models

DATA_DIR = BASE_DIR.parent / "data"


def test_list_models_reads_seed_catalog(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "data_dir", DATA_DIR)
    haier = list_models("海尔")
    assert haier["brand"] == "海尔"
    assert "BCD-470WDPG" in haier["models"]
    assert "BCD-" in haier["prefixes"]
    siemens = list_models("西门子")
    assert "KA92NV02TI" in siemens["models"]
    assert list_models("不存在的品牌")["models"] == []
    assert list_models("")["models"] == []


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    monkeypatch.setattr(settings, "jwt_secret", "test-secret-key-at-least-32-bytes-long")
    monkeypatch.setattr(settings, "data_dir", DATA_DIR)
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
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


def test_models_endpoint_and_create_appliance_without_category(client: TestClient) -> None:
    resp = client.get("/api/models", params={"brand": "美的"})
    assert resp.status_code == 200
    body = resp.json()
    assert body["brand"] == "美的"
    assert "BCD-550WKGPZM" in body["models"]
    assert client.get("/api/models", params={"brand": "未知"}).json()["models"] == []
    assert client.get("/api/models").status_code == 422

    token = client.post("/api/auth/guest").json()["access_token"]
    headers = {"Authorization": f"Bearer {token}"}
    created = client.post(
        "/api/appliances",
        json={"brand": "海尔", "model": "BCD-470WDPG", "date": "2024-01-01", "warranty": "待定"},
        headers=headers,
    )
    assert created.status_code == 200, created.text
    data = created.json()
    # 前端不再提交品类时，后端默认按冰箱/refrigerator 保存，旧接口/旧数据保持兼容
    assert data["brand"] == "海尔"
    assert data["model"] == "BCD-470WDPG"
    assert data["category"] == "冰箱"
    assert data["category_en"] == "refrigerator"
    assert client.get("/api/appliances", headers=headers).json()[0]["model"] == "BCD-470WDPG"
