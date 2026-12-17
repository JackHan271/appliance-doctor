# -*- coding: utf-8 -*-
"""P1-B05 长期记忆：规范化/去重/upsert 并发/PII/TTL/淘汰/鉴权/真实链路/评测。"""
from __future__ import annotations

from collections.abc import Generator, Iterator
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import quote

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from app import db as db_module
from app import memory as memory_module
from app.api.deps import get_db
from app.config import settings
from app.core.errors import ErrorCode
from app.db import Base, UserMemory
from app.graph import diagnosis as dg
from app.main import create_app
from app.repositories import memory as memory_repo
from app.services import memory as memory_service


@pytest.fixture
def memory_db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[sessionmaker[Session]]:
    engine = create_engine(f"sqlite:///{(tmp_path / 'memory.db').as_posix()}")
    Base.metadata.create_all(engine)
    testing_session_local = sessionmaker(bind=engine, autoflush=False)
    monkeypatch.setattr(settings, "memory_ttl_days", 90)
    monkeypatch.setattr(settings, "memory_max_per_user", 50)
    monkeypatch.setattr(settings, "memory_max_items_per_extraction", 10)
    try:
        yield testing_session_local
    finally:
        Base.metadata.drop_all(engine)
        engine.dispose()


def test_sanitize_items_normalizes_dedupes_filters_pii_and_caps() -> None:
    items = [
        {"key": "  品牌  ", "value": " 海尔 ", "category": "FACT"},
        {"key": "品牌", "value": "美的", "category": "preference"},
        {"key": "邮箱", "value": "user@example.invalid", "category": "fact"},
        {"key": "手机", "value": "13000000000", "category": "fact"},
        {"key": "", "value": "空 key"},
        {"key": "空值", "value": ""},
        "not-an-object",
        {"key": "k" * 101, "value": "超长 key"},
    ]
    cleaned, stats = memory_service.sanitize_items(items)
    assert [(i.key, i.value, i.category) for i in cleaned] == [("品牌", "美的", "preference")]
    assert stats == {"invalid": 4, "pii_rejected": 2, "duplicates": 1, "truncated": 0}

    capped, cap_stats = memory_service.sanitize_items(
        [{"key": f"k{i}", "value": "v", "category": "fact"} for i in range(5)],
        max_items=2,
    )
    assert [i.key for i in capped] == ["k0", "k1"]
    assert cap_stats["truncated"] == 3


def test_apply_items_upsert_update_ttl_filter_and_cleanup(
    memory_db: sessionmaker[Session],
) -> None:
    db = memory_db()
    try:
        now = datetime(2026, 12, 16, 12, 0, 0)
        saved, _ = memory_service.apply_items(
            db,
            "u1",
            [
                {"key": "品牌", "value": "海尔", "category": "fact"},
                {"key": "偏好", "value": "步骤简单", "category": "preference"},
            ],
            now=now,
        )
        assert saved == 2
        first = memory_repo.get_memory(db, "u1", "品牌")
        assert first is not None and first.updated_at == now

        # 同 key 覆盖并刷新 updated_at，不新增行
        saved2, _ = memory_service.apply_items(
            db,
            "u1",
            [{"key": "品牌", "value": "美的", "category": "fact"}],
            now=now + timedelta(minutes=5),
        )
        assert saved2 == 1
        rows = memory_service.list_items(db, "u1")
        assert {r["key"]: r["value"] for r in rows} == {"品牌": "美的", "偏好": "步骤简单"}
        updated = memory_repo.get_memory(db, "u1", "品牌")
        assert updated is not None and updated.updated_at == now + timedelta(minutes=5)

        # 写入一条“过期”数据（更新时间远早于 now），但写入时不能把其他未过期项误删
        memory_service.apply_items(
            db,
            "u1",
            [{"key": "旧记忆", "value": "过期值", "category": "fact"}],
            now=now - timedelta(days=120),
        )
        visible = {r["key"]: r["value"] for r in memory_service.list_items(db, "u1")}
        assert "旧记忆" not in visible
        assert visible["品牌"] == "美的"

        # TTL=0 关闭过期过滤
        original_ttl = settings.memory_ttl_days
        settings.memory_ttl_days = 0
        try:
            assert "旧记忆" in {r["key"] for r in memory_service.list_items(db, "u1")}
        finally:
            settings.memory_ttl_days = original_ttl

        deleted = memory_service.cleanup_expired(db, user_id="u1", now=now + timedelta(minutes=5))
        assert deleted == 1
        assert memory_repo.get_memory(db, "u1", "旧记忆") is None
        assert len(memory_service.list_items(db, "u1")) == 2
    finally:
        db.close()


def test_max_per_user_evicts_oldest(
    memory_db: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    db = memory_db()
    monkeypatch.setattr(settings, "memory_max_per_user", 2)
    monkeypatch.setattr(settings, "memory_ttl_days", 0)
    try:
        base = datetime(2026, 12, 16, 12, 0, 0)
        for i, key in enumerate(["一", "二", "三"]):
            memory_service.apply_items(
                db,
                "u-evict",
                [{"key": key, "value": "v", "category": "fact"}],
                now=base + timedelta(minutes=i),
            )
        rows = memory_service.list_items(db, "u-evict")
        assert {r["key"] for r in rows} == {"二", "三"}
        assert len(rows) == 2
    finally:
        db.close()


def test_integrity_error_race_retries_as_update(
    tmp_path: Path, memory_db: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    # 另一个会话先插入同 (user_id,key)，模拟并发窗口：本会话第一次查询未看到 -> 插入触发唯一约束
    other_engine = memory_db.kw.get("bind")
    assert other_engine is not None
    other_session = sessionmaker(bind=other_engine, autoflush=False)
    original_get = memory_repo.get_memory
    state = {"first": True}

    def racing_get(db: Session, user_id: str, key: str) -> UserMemory | None:
        if state["first"]:
            state["first"] = False
            other = other_session()
            try:
                other.add(
                    UserMemory(user_id=user_id, key=key, value="并发旧值", category="fact")
                )
                other.commit()
            finally:
                other.close()
            return None
        return original_get(db, user_id, key)

    monkeypatch.setattr(memory_repo, "get_memory", racing_get)
    db = memory_db()
    try:
        saved, _ = memory_service.apply_items(
            db,
            "u-race",
            [{"key": "品牌", "value": "并发新值", "category": "fact"}],
            now=datetime(2026, 12, 16, 12, 0, 0),
        )
        assert saved == 1
        rows = memory_service.list_items(db, "u-race")
        assert [(r["key"], r["value"]) for r in rows] == [("品牌", "并发新值")]
    finally:
        db.close()


def test_invalid_and_pii_never_persist(memory_db: sessionmaker[Session]) -> None:
    db = memory_db()
    try:
        saved, stats = memory_service.apply_items(
            db,
            "u-pii",
            [
                {"key": "联系方式", "value": "13000000000", "category": "fact"},
                {"key": "邮箱", "value": "user@example.invalid", "category": "fact"},
                {"key": "", "value": "x"},
                {"key": "正常", "value": "保留", "category": "fact"},
            ],
        )
        assert saved == 1
        assert stats["pii_rejected"] == 2
        assert stats["invalid"] == 1
        rows = db.query(UserMemory).filter(UserMemory.user_id == "u-pii").all()
        assert len(rows) == 1 and rows[0].key == "正常"
        serialized = str([r.to_dict() for r in rows])
        for raw in ("13000000000", "user@example.invalid"):
            assert raw not in serialized
    finally:
        db.close()


def test_memory_wrappers_extract_redacts_pii_and_respects_cap(
    memory_db: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(db_module, "SessionLocal", memory_db)
    monkeypatch.setattr(settings, "llm_mode", "mock")

    # 输入含 PII：进入 LLM 前被脱敏，不把原始手机号发给模型
    captured: list[str] = []

    def fake_chat(prompt: str, **kwargs: object) -> str:
        captured.append(prompt)
        return (
            '{"items":[{"key":"品牌","value":"海尔冰箱","category":"fact"},'
            '{"key":"偏好","value":"步骤简单","category":"preference"}]}'
        )

    monkeypatch.setattr(memory_module, "chat", fake_chat)
    items = memory_module.extract_memories("用户手机号 13000000000，冰箱不制冷")
    assert "13000000000" not in captured[0]
    assert "[手机号]" in captured[0]
    assert len(items) == 2

    monkeypatch.setattr(settings, "memory_max_items_per_extraction", 1)
    assert len(memory_module.extract_memories("冰箱不制冷")) == 1

    # 兼容包装函数：保存/读取/清理均走 service + 新 Session
    monkeypatch.setattr(settings, "memory_max_items_per_extraction", 10)
    assert memory_module.save_memories("u-wrap", items) == 2
    loaded = memory_module.load_memories("u-wrap")
    assert {r["key"]: r["value"] for r in loaded} == {
        "品牌": "海尔冰箱",
        "偏好": "步骤简单",
    }
    assert memory_module.load_memories("u-other") == []

    db = memory_db()
    try:
        db.query(UserMemory).filter(UserMemory.user_id == "u-wrap").update(
            {UserMemory.updated_at: datetime(2020, 1, 1)}, synchronize_session=False
        )
        db.commit()
    finally:
        db.close()
    assert memory_module.cleanup_expired_memories("u-wrap") == 2
    assert memory_module.load_memories("u-wrap") == []


def test_real_chain_memory_write_and_next_session_injection(
    memory_db: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(db_module, "SessionLocal", memory_db)
    monkeypatch.setattr(settings, "llm_mode", "mock")
    monkeypatch.setattr(dg, "retrieve", None)

    # 第一次会话：mock LLM 抽取并写入长期记忆（真实 service + SQLite）
    saved = memory_module.remember_from_conversation(
        "user-A", "冷藏室不制冷", "疑似传感器故障，建议联系售后", []
    )
    assert saved == 2
    assert {m["key"] for m in memory_module.load_memories("user-A")} == {"品牌", "结论"}
    assert memory_module.load_memories("user-B") == []

    # 第二次会话（同用户）：诊断首轮 prompt 注入长期记忆；不同用户不串扰
    prompts: list[str] = []

    def fake_diagnose_chat(prompt: str, **kwargs: object) -> str:
        prompts.append(prompt)
        return (
            '{"hypotheses":["传感器故障"],"need_more_info":false,"question":"",'
            '"diagnosis":"可能是传感器故障，建议联系官方售后。","safety_level":"red"}'
        )

    monkeypatch.setattr(dg, "chat", fake_diagnose_chat)
    base_state = {
        "brand": "海尔",
        "category": "refrigerator",
        "fault_code": "E1",
        "symptom": "又不制冷了",
        "turn": 0,
        "max_turns": 3,
        "history": [],
        "hypotheses": [],
        "summary": "",
        "checked": [],
    }
    dg.diagnose({**base_state, "user_id": "user-A"})
    assert "【用户长期记忆" in prompts[-1]
    assert "海尔冰箱" in prompts[-1]

    dg.diagnose({**base_state, "user_id": "user-B"})
    assert "【用户长期记忆" not in prompts[-1]

    # 记忆过期后不再注入
    db = memory_db()
    try:
        db.query(UserMemory).filter(UserMemory.user_id == "user-A").update(
            {UserMemory.updated_at: datetime(2020, 1, 1)}, synchronize_session=False
        )
        db.commit()
    finally:
        db.close()
    dg.diagnose({**base_state, "user_id": "user-A"})
    assert "【用户长期记忆" not in prompts[-1]


def test_memory_api_owner_only_list_delete_and_clear(
    memory_db: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "jwt_secret", "test-secret-key-at-least-32-bytes-long")
    app = create_app()

    def override_get_db() -> Generator[Session, None, None]:
        db = memory_db()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = override_get_db
    client = TestClient(app)
    try:
        token_a = client.post("/api/auth/guest").json()
        token_b = client.post("/api/auth/guest").json()
        uid_a, uid_b = token_a["user_id"], token_b["user_id"]
        headers_a = {"Authorization": f"Bearer {token_a['access_token']}"}
        headers_b = {"Authorization": f"Bearer {token_b['access_token']}"}

        seed_db = memory_db()
        try:
            seed_db.add_all(
                [
                    UserMemory(user_id=uid_a, key="品牌", value="海尔冰箱", category="fact"),
                    UserMemory(user_id=uid_a, key="偏好", value="步骤简单", category="preference"),
                    UserMemory(user_id=uid_b, key="品牌", value="美的冰箱", category="fact"),
                    UserMemory(user_id=uid_b, key="专属", value="B 的记忆", category="fact"),
                ]
            )
            seed_db.commit()
        finally:
            seed_db.close()

        # 查看只返回自己的
        assert {m["key"] for m in client.get("/api/memory", headers=headers_a).json()} == {
            "品牌",
            "偏好",
        }
        assert {m["key"] for m in client.get("/api/memory", headers=headers_b).json()} == {
            "品牌",
            "专属",
        }

        # 按 key 删除自己的（URL 编码中文）
        res = client.delete(f"/api/memory/{quote('偏好')}", headers=headers_a)
        assert res.status_code == 200
        assert res.json() == {"ok": True, "deleted": 1, "key": "偏好"}
        assert {m["key"] for m in client.get("/api/memory", headers=headers_a).json()} == {"品牌"}

        # 再删同一 key（A 已无该条）-> 404；B 的同名“品牌”毫发无损
        err = client.delete(f"/api/memory/{quote('品牌')}x", headers=headers_a)
        assert err.status_code == 404 and err.json()["code"] == ErrorCode.NOT_FOUND
        err2 = client.delete(f"/api/memory/{quote('专属')}", headers=headers_a)
        assert err2.status_code == 404 and err2.json()["code"] == ErrorCode.NOT_FOUND
        assert {m["key"] for m in client.get("/api/memory", headers=headers_b).json()} == {
            "品牌",
            "专属",
        }

        # 清空 A 不影响 B
        cleared = client.delete("/api/memory", headers=headers_a)
        assert cleared.status_code == 200 and cleared.json() == {"ok": True, "deleted": 1}
        assert client.get("/api/memory", headers=headers_a).json() == []
        assert {m["key"] for m in client.get("/api/memory", headers=headers_b).json()} == {
            "品牌",
            "专属",
        }

        # 无 token -> 401 统一错误体
        unauth = client.delete(f"/api/memory/{quote('品牌')}")
        assert unauth.status_code == 401 and unauth.json()["code"] == ErrorCode.UNAUTHORIZED
    finally:
        client.close()
        app.dependency_overrides.clear()


def test_memory_eval_offline_metrics_and_no_raw_pii_in_report(tmp_path: Path) -> None:
    from eval.memory_eval import run_memory_eval

    report_path = tmp_path / "memory_report.json"
    report = run_memory_eval(report_path=report_path)
    summary = report["summary"]
    assert summary["cases_total"] == 13
    assert summary["cases_passed"] == summary["cases_total"]
    assert summary["memory_accuracy"] == 1.0
    assert summary["cross_user_bleed_rate"] == 0.0
    assert summary["pii_persistence_rate"] == 0.0
    assert summary["stale_cleanup_rate"] == 1.0
    assert summary["eviction_pass_rate"] == 1.0
    assert report_path.exists()
    text = report_path.read_text(encoding="utf-8")
    for raw in ("13000000000", "user@example.invalid", "11010519491231000X"):
        assert raw not in text
