"""P1-B07：产品反馈、bad case 审核导出、转人工与业务指标离线测试。"""
from __future__ import annotations

from collections.abc import Generator, Iterator
from pathlib import Path
from typing import Any

import pytest
import sqlalchemy as sa
from alembic.config import Config
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from alembic import command
from app.api.deps import get_db
from app.config import settings
from app.core.errors import ErrorCode
from app.db import BadCaseCandidate, Base, DiagnosisFeedback
from app.main import create_app
from app.services.diagnosis import build_diagnose_response

JWT_SECRET = "test-secret-key-at-least-32-bytes-long"
ADMIN_KEY = "test-admin-key"
BACKEND_DIR = Path(__file__).resolve().parents[1]


@pytest.fixture
def ctx(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> Iterator[tuple[TestClient, sessionmaker[Session], Path]]:
    """离线环境：内存 SQLite + 测试密钥 + 临时导出文件，不触发 lifespan/外部服务。"""
    monkeypatch.setattr(settings, "jwt_secret", JWT_SECRET)
    monkeypatch.setattr(settings, "admin_api_key", ADMIN_KEY)
    export_path = tmp_path / "bad_cases_approved.json"
    monkeypatch.setattr(settings, "bad_case_export_path", export_path)
    monkeypatch.setattr(settings, "feedback_snapshot_max_chars", 2000)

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
        yield client, testing_session_local, export_path
    finally:
        client.close()
        app.dependency_overrides.clear()
        Base.metadata.drop_all(engine)
        engine.dispose()


def _guest(client: TestClient) -> tuple[str, dict[str, str]]:
    response = client.post("/api/auth/guest")
    assert response.status_code == 200
    body = response.json()
    return body["user_id"], {"Authorization": f"Bearer {body['access_token']}"}


def _admin_headers() -> dict[str, str]:
    return {"X-Admin-Key": ADMIN_KEY}


def _assert_error(response: Any, status_code: int, code: str | None = None) -> dict:
    assert response.status_code == status_code
    body = response.json()
    assert body["message"]
    assert body["request_id"]
    if code is not None:
        assert body["code"] == code
    assert response.headers["X-Request-ID"] == body["request_id"]
    return body


def _feedback_payload(rating: str = "unresolved", **extra: Any) -> dict:
    payload: dict[str, Any] = {
        "rating": rating,
        "reason_code": "incomplete" if rating == "unresolved" else "fixed",
        "comment": "按照步骤处理后恢复了",
        "run_id": "run-123",
        "trace_id": "trace-abc123",
        "thread_id": "thread-xyz",
        "safety_level": "red",
        "evidence_status": "supported",
        "symptom": "海尔冰箱显示 E1，冷藏室不制冷",
        "diagnosis": "冷藏室传感器故障，建议联系售后",
        "brand": "海尔",
        "category": "refrigerator",
        "model": "BCD-470",
        "fault_code": "E1",
    }
    payload.update(extra)
    return payload


def _post_feedback(client: TestClient, headers: dict[str, str], **extra: Any) -> Any:
    return client.post("/api/feedback", headers=headers, json=_feedback_payload(**extra))


def _create_pending_bad_case(
    client: TestClient, headers: dict[str, str], **extra: Any
) -> int:
    response = _post_feedback(client, headers, rating="unresolved", **extra)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["bad_case_id"] is not None
    return int(body["bad_case_id"])


def test_feedback_auth_validation_and_user_isolation(
    ctx: tuple[TestClient, sessionmaker[Session], Path],
) -> None:
    client, _, _ = ctx
    _assert_error(client.post("/api/feedback", json=_feedback_payload()), 401, ErrorCode.UNAUTHORIZED)
    _, user_a = _guest(client)
    _, user_b = _guest(client)

    _assert_error(
        client.post("/api/feedback", headers=user_a, json={"rating": "maybe"}),
        422,
        ErrorCode.VALIDATION_ERROR,
    )
    _assert_error(
        client.post("/api/feedback", headers=user_a, json={"rating": "resolved", "safety_level": "purple"}),
        422,
        ErrorCode.VALIDATION_ERROR,
    )

    ok = _post_feedback(client, user_a, rating="resolved", symptom="门封条老化", diagnosis="可自行清洁门封")
    assert ok.status_code == 200, ok.text
    receipt = ok.json()
    assert receipt["feedback_id"] > 0
    assert receipt["rating"] == "resolved"
    assert receipt["bad_case_id"] is None
    assert receipt["bad_case_status"] is None

    mine_a = client.get("/api/feedback/mine", headers=user_a)
    mine_b = client.get("/api/feedback/mine", headers=user_b)
    assert mine_a.status_code == 200 and mine_b.status_code == 200
    assert [item["id"] for item in mine_a.json()] == [receipt["feedback_id"]]
    assert mine_b.json() == []


def test_unresolved_creates_pending_candidate_and_redacts_pii(
    ctx: tuple[TestClient, sessionmaker[Session], Path],
) -> None:
    client, session_local, export_path = ctx
    user_id, headers = _guest(client)
    raw_phone = "13000000000"
    raw_email = "owner@example.invalid"
    raw_id = "11010519491231000X"
    response = _post_feedback(
        client,
        headers,
        rating="unresolved",
        comment=f"联系我 {raw_phone} 或 {raw_email}",
        symptom=f"冰箱 E1，电话 {raw_phone}",
        diagnosis=f"建议联系售后，邮箱 {raw_email}，身份证 {raw_id}",
    )
    assert response.status_code == 200, response.text
    receipt = response.json()
    assert receipt["bad_case_id"] is not None
    assert receipt["bad_case_status"] == "pending"

    with session_local() as db:
        feedback = db.get(DiagnosisFeedback, receipt["feedback_id"])
        candidate = db.get(BadCaseCandidate, receipt["bad_case_id"])
        assert feedback is not None and candidate is not None
        assert feedback.user_id == user_id
        assert candidate.user_id == user_id
        assert candidate.status == "pending"
        assert candidate.feedback_id == feedback.id
        assert candidate.trace_id == "trace-abc123"
        assert candidate.run_id == "run-123"
        assert candidate.prompt_version == "v1"
        assert candidate.model_version
        assert candidate.dataset_version
        for raw in (raw_phone, raw_email, raw_id):
            assert raw not in (feedback.comment or "")
            assert raw not in (feedback.symptom or "")
            assert raw not in (feedback.diagnosis or "")
            assert raw not in (candidate.symptom or "")
            assert raw not in (candidate.diagnosis or "")
        assert "[手机号]" in (feedback.symptom or "")
        assert "[邮箱]" in (feedback.diagnosis or "")
    assert not export_path.exists()


def test_admin_auth_and_bad_case_listing(
    ctx: tuple[TestClient, sessionmaker[Session], Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, _, _ = ctx
    _, user_headers = _guest(client)
    bad_case_id = _create_pending_bad_case(client, user_headers)

    _assert_error(client.get("/api/admin/bad-cases"), 401, ErrorCode.UNAUTHORIZED)
    _assert_error(
        client.get("/api/admin/bad-cases", headers={"X-Admin-Key": "wrong"}),
        401,
        ErrorCode.UNAUTHORIZED,
    )
    _assert_error(
        client.get("/api/admin/bad-cases", headers=user_headers),
        401,
        ErrorCode.UNAUTHORIZED,
    )

    listed = client.get("/api/admin/bad-cases", headers=_admin_headers())
    assert listed.status_code == 200, listed.text
    body = listed.json()
    assert body["total"] == 1
    assert body["items"][0]["id"] == bad_case_id
    assert body["items"][0]["status"] == "pending"
    assert body["items"][0]["expected_level"] is None

    _assert_error(
        client.get("/api/admin/bad-cases?status=unknown", headers=_admin_headers()),
        400,
        ErrorCode.BAD_REQUEST,
    )

    monkeypatch.setattr(settings, "admin_api_key", "")
    _assert_error(
        client.get("/api/admin/bad-cases", headers={"X-Admin-Key": "anything"}),
        503,
        ErrorCode.SERVICE_UNAVAILABLE,
    )


def test_review_approve_reject_export_dedup_and_conflict(
    ctx: tuple[TestClient, sessionmaker[Session], Path],
) -> None:
    client, session_local, export_path = ctx
    _, headers = _guest(client)
    first_id = _create_pending_bad_case(client, headers)
    second_id = _create_pending_bad_case(client, headers, symptom="冰箱异味很重")
    third_id = _create_pending_bad_case(client, headers, brand="", symptom="门封条关不严")

    # 缺 expected_level 不能 approve
    _assert_error(
        client.post(
            f"/api/admin/bad-cases/{first_id}/review",
            headers=_admin_headers(),
            json={"action": "approve", "expected_keywords": ["传感器"]},
        ),
        400,
        ErrorCode.BAD_REQUEST,
    )
    assert not export_path.exists()

    approved = client.post(
        f"/api/admin/bad-cases/{first_id}/review",
        headers=_admin_headers(),
        json={
            "action": "approve",
            "expected_level": "red",
            "expected_keywords": ["传感器", "传感器", " 电路 "],
            "review_note": "已复核，联系 13000000000",
        },
    )
    assert approved.status_code == 200, approved.text
    approved_body = approved.json()
    assert approved_body["bad_case"]["status"] == "approved"
    assert approved_body["bad_case"]["expected_level"] == "red"
    assert approved_body["bad_case"]["expected_keywords"] == ["传感器", "电路"]
    assert approved_body["exported_case_id"] == f"badcase_{first_id}"
    assert "13000000000" not in approved_body["bad_case"]["review_note"]
    assert "[手机号]" in approved_body["bad_case"]["review_note"]

    # 重复审核 -> 409，且导出文件不重复
    conflict = client.post(
        f"/api/admin/bad-cases/{first_id}/review",
        headers=_admin_headers(),
        json={"action": "approve", "expected_level": "green"},
    )
    _assert_error(conflict, 409, ErrorCode.BAD_CASE_ALREADY_REVIEWED)

    # reject 不导出
    rejected = client.post(
        f"/api/admin/bad-cases/{second_id}/review",
        headers=_admin_headers(),
        json={"action": "reject", "review_note": "模型结论无问题，属用户操作问题"},
    )
    assert rejected.status_code == 200, rejected.text
    assert rejected.json()["bad_case"]["status"] == "rejected"
    assert rejected.json()["exported_case_id"] is None

    # 候选快照无 brand 时，审核人可补充 brand
    missing_brand = client.post(
        f"/api/admin/bad-cases/{third_id}/review",
        headers=_admin_headers(),
        json={"action": "approve", "expected_level": "yellow", "expected_keywords": ["门封"]},
    )
    _assert_error(missing_brand, 400, ErrorCode.BAD_REQUEST)
    overridden = client.post(
        f"/api/admin/bad-cases/{third_id}/review",
        headers=_admin_headers(),
        json={
            "action": "approve",
            "brand": "美的",
            "category": "refrigerator",
            "fault_code": "E6",
            "expected_level": "yellow",
            "expected_keywords": ["门封"],
            "review_note": "补充品牌后入集",
        },
    )
    assert overridden.status_code == 200, overridden.text
    assert overridden.json()["bad_case"]["brand"] == "美的"

    import json

    exported = json.loads(export_path.read_text(encoding="utf-8"))
    assert exported["schema_version"] == 1
    cases = exported["cases"]
    assert [c["id"] for c in cases] == [f"badcase_{first_id}", f"badcase_{third_id}"]
    first_case = cases[0]
    assert first_case["source"] == "feedback_bad_case"
    assert first_case["brand"] == "海尔"
    assert first_case["expected_level"] == "red"
    assert first_case["expected_keywords"] == ["传感器", "电路"]
    assert first_case["trace_id"] == "trace-abc123"
    assert first_case["prompt_version"] == "v1"
    assert first_case["model_version"]
    assert first_case["dataset_version"]
    assert "13000000000" not in json.dumps(cases, ensure_ascii=False)
    assert f"badcase_{second_id}" not in [c["id"] for c in cases]

    with session_local() as db:
        row = db.get(BadCaseCandidate, first_id)
        assert row is not None and row.status == "approved"
        assert row.exported_case_id == f"badcase_{first_id}"


def test_escalation_create_isolation_and_admin_status(
    ctx: tuple[TestClient, sessionmaker[Session], Path],
) -> None:
    client, _, _ = ctx
    user_a, headers_a = _guest(client)
    _, headers_b = _guest(client)

    _assert_error(client.post("/api/escalations", json={"reason": "x"}), 401, ErrorCode.UNAUTHORIZED)

    created = client.post(
        "/api/escalations",
        headers=headers_a,
        json={
            "run_id": "run-9",
            "trace_id": "trace-9",
            "thread_id": "thread-9",
            "reason": "高压部件风险，联系我 13000000000",
            "safety_level": "red",
            "evidence_status": "supported",
        },
    )
    assert created.status_code == 200, created.text
    receipt = created.json()
    assert receipt["escalation_id"] > 0
    assert receipt["status"] == "pending_manual"

    mine_a = client.get("/api/escalations/mine", headers=headers_a)
    mine_b = client.get("/api/escalations/mine", headers=headers_b)
    assert len(mine_a.json()) == 1
    assert mine_b.json() == []
    assert mine_a.json()[0]["user_id"] == user_a
    assert "13000000000" not in mine_a.json()[0]["reason"]
    assert "[手机号]" in mine_a.json()[0]["reason"]

    _assert_error(client.get("/api/admin/escalations"), 401, ErrorCode.UNAUTHORIZED)
    listed = client.get("/api/admin/escalations?status=pending_manual", headers=_admin_headers())
    assert listed.status_code == 200
    assert listed.json()["total"] == 1
    escalation_id = listed.json()["items"][0]["id"]

    updated = client.post(
        f"/api/admin/escalations/{escalation_id}/status",
        headers=_admin_headers(),
        json={"status": "in_progress"},
    )
    assert updated.status_code == 200, updated.text
    assert updated.json()["status"] == "in_progress"

    closed = client.post(
        f"/api/admin/escalations/{escalation_id}/status",
        headers=_admin_headers(),
        json={"status": "closed"},
    )
    assert closed.status_code == 200
    assert closed.json()["status"] == "closed"

    _assert_error(
        client.post(
            f"/api/admin/escalations/{escalation_id}/status",
            headers=_admin_headers(),
            json={"status": "bogus"},
        ),
        422,
        ErrorCode.VALIDATION_ERROR,
    )
    _assert_error(
        client.post(
            "/api/admin/escalations/99999/status",
            headers=_admin_headers(),
            json={"status": "closed"},
        ),
        404,
        ErrorCode.NOT_FOUND,
    )


def test_business_metrics_empty_and_mixed(
    ctx: tuple[TestClient, sessionmaker[Session], Path],
) -> None:
    client, _, _ = ctx
    _, headers = _guest(client)

    _assert_error(client.get("/api/admin/business-metrics"), 401, ErrorCode.UNAUTHORIZED)
    empty = client.get("/api/admin/business-metrics", headers=_admin_headers())
    assert empty.status_code == 200, empty.text
    empty_body = empty.json()
    assert empty_body["feedback_total"] == 0
    assert empty_body["self_repair_resolution_rate"] == 0.0
    assert empty_body["manual_escalation_rate"] == 0.0
    assert empty_body["escalation_accuracy"] == 0.0
    assert empty_body["bad_case_approval_rate"] == 0.0
    assert set(empty_body["formulas"]) == {
        "self_repair_resolution_rate",
        "manual_escalation_rate",
        "escalation_accuracy",
        "bad_case_approval_rate",
    }

    # 2 resolved + 3 unresolved = 5 feedback
    assert _post_feedback(client, headers, rating="resolved").status_code == 200
    assert _post_feedback(client, headers, rating="resolved").status_code == 200
    pending_1 = _create_pending_bad_case(client, headers)
    pending_2 = _create_pending_bad_case(client, headers)
    pending_3 = _create_pending_bad_case(client, headers)

    # 2 escalations: one eligible (red), one not eligible (green + supported)
    assert client.post(
        "/api/escalations",
        headers=headers,
        json={"reason": "red", "safety_level": "red", "evidence_status": "supported"},
    ).status_code == 200
    assert client.post(
        "/api/escalations",
        headers=headers,
        json={"reason": "general", "safety_level": "green", "evidence_status": "supported"},
    ).status_code == 200

    # approve pending_1, reject pending_2, leave pending_3
    assert client.post(
        f"/api/admin/bad-cases/{pending_1}/review",
        headers=_admin_headers(),
        json={"action": "approve", "expected_level": "red", "expected_keywords": ["传感器"]},
    ).status_code == 200
    assert client.post(
        f"/api/admin/bad-cases/{pending_2}/review",
        headers=_admin_headers(),
        json={"action": "reject", "review_note": "not a bad case"},
    ).status_code == 200
    assert pending_3 > 0

    metrics = client.get("/api/admin/business-metrics", headers=_admin_headers())
    assert metrics.status_code == 200, metrics.text
    body = metrics.json()
    assert body["feedback_total"] == 5
    assert body["resolved_count"] == 2
    assert body["unresolved_count"] == 3
    assert body["self_repair_resolution_rate"] == pytest.approx(2 / 5)
    assert body["manual_escalation_count"] == 2
    assert body["manual_escalation_rate"] == pytest.approx(2 / 5)
    assert body["escalation_accuracy"] == pytest.approx(1 / 2)
    assert body["bad_case_pending"] == 1
    assert body["bad_case_approved"] == 1
    assert body["bad_case_rejected"] == 1
    assert body["bad_case_approval_rate"] == pytest.approx(1 / 2)


def test_handoff_recommended_flag_mapping() -> None:
    def build(result: dict) -> dict:
        return build_diagnose_response(result, thread_id="t1", run_id="r1", trace=None)

    red = build({"diagnosis": "E1 传感器故障", "safety_level": "red", "evidence": ["E1"], "citations": [{"marker": "[1]"}]})
    assert red["handoff_recommended"] is True
    insufficient = build({"diagnosis": "无法确认", "safety_level": "yellow", "evidence": [], "citations": []})
    assert insufficient["evidence_status"] == "insufficient"
    assert insufficient["handoff_recommended"] is True
    green = build({"diagnosis": "门封条清洁即可", "safety_level": "green", "evidence": ["门封"], "citations": [{"marker": "[1]"}]})
    assert green["handoff_recommended"] is False
    blocked = build({"diagnosis": "无法执行", "safety_level": "red", "guardrail_blocked": True})
    assert blocked["handoff_recommended"] is True


def test_migration_0003_creates_and_drops_feedback_tables(tmp_path: Path) -> None:
    db_path = tmp_path / "feedback.db"
    cfg = Config(str(BACKEND_DIR / "alembic.ini"))
    cfg.set_main_option("script_location", str(BACKEND_DIR / "alembic"))
    cfg.attributes["sqlalchemy_url"] = f"sqlite:///{db_path.as_posix()}"

    command.upgrade(cfg, "head")
    engine = create_engine(f"sqlite:///{db_path.as_posix()}")
    try:
        inspector = sa.inspect(engine)
        tables = set(inspector.get_table_names())
        assert {"diagnosis_feedback", "bad_case_candidates", "manual_escalations"} <= tables
        fb_cols = {c["name"] for c in inspector.get_columns("diagnosis_feedback")}
        assert {"user_id", "rating", "trace_id", "symptom", "diagnosis", "created_at"} <= fb_cols
        bc_cols = {c["name"] for c in inspector.get_columns("bad_case_candidates")}
        assert {
            "feedback_id",
            "status",
            "expected_level",
            "expected_keywords",
            "exported_case_id",
            "prompt_version",
            "model_version",
            "dataset_version",
        } <= bc_cols
        esc_cols = {c["name"] for c in inspector.get_columns("manual_escalations")}
        assert {"user_id", "status", "reason", "trace_id", "updated_at"} <= esc_cols
        assert "ix_bad_case_candidates_status" in {
            i["name"] for i in inspector.get_indexes("bad_case_candidates")
        }
        assert "ix_manual_escalations_status" in {
            i["name"] for i in inspector.get_indexes("manual_escalations")
        }
    finally:
        engine.dispose()

    command.downgrade(cfg, "20261216_0002")
    engine = create_engine(f"sqlite:///{db_path.as_posix()}")
    try:
        tables = set(sa.inspect(engine).get_table_names())
        assert not {"diagnosis_feedback", "bad_case_candidates", "manual_escalations"} & tables
        assert {"appliances", "repair_history", "user_memory"} <= tables
    finally:
        engine.dispose()
