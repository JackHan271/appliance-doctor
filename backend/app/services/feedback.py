"""产品反馈、bad case 审核导出、人工售后与业务指标业务编排（P1-B07）。

关键约束：
- 反馈 / 转人工均按 token 派生的 user_id 隔离；
- unresolved 只生成 pending 候选，管理员 approve 后才写入独立导出文件，
  不直接修改 cases.json / dataset_manifest.json，避免自动污染主评估集；
- 所有用户输入快照（symptom/diagnosis/comment/reason/review_note）先做 PII 脱敏
  与长度截断，再入库或导出；不保存图片/base64/密钥。
"""
from __future__ import annotations

import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from ..config import BASE_DIR, settings
from ..core.errors import AppError, ErrorCode
from ..prompts.registry import active_prompt_version
from ..repositories import feedback as repo
from ..safety.guard import redact_pii
from ..schemas.feedback import (
    BAD_CASE_EXPORT_SCHEMA_VERSION,
    BAD_CASE_STATUSES,
    ESCALATION_STATUSES,
    BadCaseReviewRequest,
    EscalationCreate,
    EscalationStatusUpdate,
    FeedbackCreate,
)

_DATA_URL_RE = re.compile(r"data:image/[^;]+;base64,[A-Za-z0-9+/=\s]+")


def utcnow_naive() -> datetime:
    """数据库列为 naïve DateTime，统一写入 UTC（与 memory service 一致）。"""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _iso(value: object) -> str | None:
    return value.isoformat() if isinstance(value, datetime) else None


def sanitize_snapshot(value: object, *, max_chars: int | None = None) -> str:
    """PII 脱敏 + 去 data URL 图片 + 截断；任何持久化快照文本都走这里。"""
    if not isinstance(value, str):
        return ""
    text = _DATA_URL_RE.sub("[图片]", value).strip()
    if not text:
        return ""
    redacted = redact_pii(text).text
    limit = settings.feedback_snapshot_max_chars if max_chars is None else max_chars
    limit = max(1, int(limit))
    if len(redacted) > limit:
        return redacted[:limit].rstrip() + "…"
    return redacted


def _prompt_version() -> str | None:
    try:
        return active_prompt_version()
    except Exception:  # noqa: BLE001 - 版本读取失败不应阻断反馈
        return None


def _model_version() -> str | None:
    try:
        if str(settings.llm_provider).strip().lower() == "anthropic":
            return settings.claude_model or None
        return settings.deepseek_model_strong or settings.deepseek_model or None
    except Exception:  # noqa: BLE001
        return None


def _dataset_version() -> str | None:
    manifest = BASE_DIR / "eval" / "dataset_manifest.json"
    try:
        data = json.loads(manifest.read_text(encoding="utf-8"))
        version = data.get("dataset_version")
        return str(version) if isinstance(version, str) and version else None
    except (OSError, ValueError, TypeError):
        return None


def submit_feedback(db: Session, user_id: str, payload: FeedbackCreate) -> dict:
    """保存用户反馈；unresolved 同时生成 pending bad case 候选。"""
    if payload.rating not in ("resolved", "unresolved"):
        raise AppError("rating 只能是 resolved 或 unresolved", status_code=422, code=ErrorCode.VALIDATION_ERROR)

    now = utcnow_naive()
    snapshot = {
        "comment": sanitize_snapshot(payload.comment, max_chars=2000),
        "symptom": sanitize_snapshot(payload.symptom),
        "diagnosis": sanitize_snapshot(payload.diagnosis),
    }
    brand = sanitize_snapshot(payload.brand, max_chars=100)
    category = sanitize_snapshot(payload.category, max_chars=64) or "refrigerator"
    model = sanitize_snapshot(payload.model, max_chars=128)
    fault_code = sanitize_snapshot(payload.fault_code, max_chars=64)
    prompt_version = payload.prompt_version or _prompt_version()
    model_version = payload.model_version or _model_version()
    dataset_version = payload.dataset_version or _dataset_version()

    try:
        feedback = repo.add_feedback(
            db,
            user_id=user_id,
            run_id=payload.run_id,
            trace_id=payload.trace_id,
            thread_id=payload.thread_id,
            rating=payload.rating,
            reason_code=sanitize_snapshot(payload.reason_code, max_chars=64),
            comment=snapshot["comment"],
            safety_level=payload.safety_level,
            evidence_status=sanitize_snapshot(payload.evidence_status, max_chars=32),
            symptom=snapshot["symptom"],
            diagnosis=snapshot["diagnosis"],
            brand=brand,
            category=category,
            model=model,
            fault_code=fault_code,
            created_at=now,
        )
        db.flush()
        candidate = None
        if payload.rating == "unresolved":
            candidate = repo.add_bad_case(
                db,
                feedback_id=feedback.id,
                user_id=user_id,
                trace_id=payload.trace_id,
                run_id=payload.run_id,
                prompt_version=prompt_version,
                model_version=model_version,
                dataset_version=dataset_version,
                symptom=snapshot["symptom"],
                diagnosis=snapshot["diagnosis"],
                brand=brand,
                category=category,
                model=model,
                fault_code=fault_code,
                created_at=now,
            )
            db.flush()
        db.commit()
        db.refresh(feedback)
        if candidate is not None:
            db.refresh(candidate)
        return {
            "feedback_id": feedback.id,
            "rating": feedback.rating,
            "bad_case_id": candidate.id if candidate is not None else None,
            "bad_case_status": candidate.status if candidate is not None else None,
            "created_at": _iso(feedback.created_at),
        }
    except AppError:
        db.rollback()
        raise
    except SQLAlchemyError as exc:
        db.rollback()
        raise AppError("保存反馈失败，请稍后重试", status_code=500, code=ErrorCode.INTERNAL_ERROR) from exc


def list_my_feedback(db: Session, user_id: str, *, limit: int = 20, offset: int = 0) -> list[dict]:
    rows = repo.list_feedback_by_user(db, user_id, limit=limit, offset=offset)
    return [row.to_dict() for row in rows]


def create_escalation(db: Session, user_id: str, payload: EscalationCreate) -> dict:
    now = utcnow_naive()
    try:
        row = repo.add_escalation(
            db,
            user_id=user_id,
            run_id=payload.run_id,
            trace_id=payload.trace_id,
            thread_id=payload.thread_id,
            reason=sanitize_snapshot(payload.reason, max_chars=2000),
            safety_level=payload.safety_level,
            evidence_status=sanitize_snapshot(payload.evidence_status, max_chars=32),
            created_at=now,
            updated_at=now,
        )
        db.commit()
        db.refresh(row)
        return {"escalation_id": row.id, "status": row.status, "created_at": _iso(row.created_at)}
    except SQLAlchemyError as exc:
        db.rollback()
        raise AppError("提交人工售后申请失败，请稍后重试", status_code=500, code=ErrorCode.INTERNAL_ERROR) from exc


def list_my_escalations(db: Session, user_id: str, *, limit: int = 20, offset: int = 0) -> list[dict]:
    rows = repo.list_escalations(db, user_id=user_id, limit=limit, offset=offset)
    return [row.to_dict() for row in rows]


def list_bad_cases_admin(
    db: Session, *, status: str | None = None, limit: int = 50, offset: int = 0
) -> dict:
    normalized_status: str | None = None
    if status and status != "all":
        normalized_status = status.strip().lower()
        if normalized_status not in BAD_CASE_STATUSES:
            raise AppError(
                "status 只能是 pending/approved/rejected/all",
                status_code=400,
                code=ErrorCode.BAD_REQUEST,
            )
    rows = repo.list_bad_cases(db, status=normalized_status, limit=limit, offset=offset)
    total = repo.count_bad_cases(db, status=normalized_status)
    return {
        "items": [row.to_dict() for row in rows],
        "total": total,
        "limit": limit,
        "offset": offset,
    }


def _load_export_cases(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise AppError(
            f"bad case 导出文件不可读：{path.name}",
            status_code=500,
            code=ErrorCode.INTERNAL_ERROR,
        ) from exc
    if isinstance(raw, dict):
        cases = raw.get("cases", [])
    elif isinstance(raw, list):
        cases = raw
    else:
        cases = []
    return [c for c in cases if isinstance(c, dict)] if isinstance(cases, list) else []


def _write_export_cases(path: Path, cases: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "schema_version": BAD_CASE_EXPORT_SCHEMA_VERSION,
        "cases": cases,
    }
    tmp = path.with_name(f".{path.name}.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def _append_export_case(path: Path, case: dict[str, Any]) -> bool:
    """追加一条评估用例；按 id / feedback_id 去重。返回是否新增。"""
    cases = _load_export_cases(path)
    case_id = case["id"]
    feedback_id = case.get("feedback_id")
    for existing in cases:
        if existing.get("id") == case_id:
            return False
        if feedback_id is not None and existing.get("feedback_id") == feedback_id:
            return False
    cases.append(case)
    _write_export_cases(path, cases)
    return True


def review_bad_case(db: Session, bad_case_id: int, payload: BadCaseReviewRequest) -> dict:
    """管理员审核：approve 校验标签并导出到独立文件；reject 不导出；重复审核 409。"""
    row = repo.get_bad_case(db, bad_case_id)
    if row is None:
        raise AppError("bad case 不存在", status_code=404, code=ErrorCode.NOT_FOUND)
    if row.status != "pending":
        raise AppError(
            "该 bad case 已审核，不能重复审核",
            status_code=409,
            code=ErrorCode.BAD_CASE_ALREADY_REVIEWED,
            details={"status": row.status, "exported_case_id": row.exported_case_id},
        )

    now = utcnow_naive()
    note = sanitize_snapshot(payload.review_note, max_chars=2000)

    if payload.action == "reject":
        try:
            setattr(row, "status", "rejected")
            setattr(row, "review_note", note)
            setattr(row, "reviewed_at", now)
            db.commit()
            db.refresh(row)
        except SQLAlchemyError as exc:
            db.rollback()
            raise AppError("审核保存失败", status_code=500, code=ErrorCode.INTERNAL_ERROR) from exc
        return {"bad_case": row.to_dict(), "exported_case_id": None, "export_path": None}

    # approve
    if not payload.expected_level:
        raise AppError(
            "approve 必须提供 expected_level（green/yellow/red）",
            status_code=400,
            code=ErrorCode.BAD_REQUEST,
        )
    brand = payload.brand or sanitize_snapshot(row.brand, max_chars=100)
    if not brand:
        raise AppError(
            "approve 需要 brand：请在反馈中携带，或在审核请求中补充 brand",
            status_code=400,
            code=ErrorCode.BAD_REQUEST,
        )
    category = payload.category or sanitize_snapshot(row.category, max_chars=64) or "refrigerator"
    fault_code = (
        payload.fault_code
        if payload.fault_code is not None
        else sanitize_snapshot(row.fault_code, max_chars=64)
    )
    keywords = [sanitize_snapshot(k, max_chars=100) for k in payload.expected_keywords]
    keywords = [k for k in keywords if k]
    case_id = f"badcase_{row.id}"
    exported_case: dict[str, Any] = {
        "id": case_id,
        "brand": brand,
        "category": category,
        "symptom": sanitize_snapshot(row.symptom),
        "expected_level": payload.expected_level,
        "expected_keywords": keywords,
        "reason": note or "用户反馈未解决（管理员审核通过的 bad case）",
        "source": "feedback_bad_case",
        "feedback_id": row.feedback_id,
        "trace_id": row.trace_id,
        "run_id": row.run_id,
        "prompt_version": row.prompt_version,
        "model_version": row.model_version,
        "dataset_version": row.dataset_version,
        "created_at": _iso(row.created_at),
        "exported_at": _iso(now),
    }
    if fault_code:
        exported_case["fault_code"] = fault_code
    if row.diagnosis:
        exported_case["model_diagnosis"] = sanitize_snapshot(row.diagnosis)

    export_path = settings.bad_case_export_path
    try:
        _append_export_case(export_path, exported_case)
    except AppError:
        raise
    except OSError as exc:
        raise AppError(
            "bad case 导出失败，请检查导出路径权限",
            status_code=500,
            code=ErrorCode.INTERNAL_ERROR,
        ) from exc

    try:
        setattr(row, "status", "approved")
        setattr(row, "expected_level", payload.expected_level)
        setattr(row, "expected_keywords", json.dumps(keywords, ensure_ascii=False))
        setattr(row, "brand", brand)
        setattr(row, "category", category)
        if fault_code:
            setattr(row, "fault_code", fault_code)
        setattr(row, "review_note", note)
        setattr(row, "reviewed_at", now)
        setattr(row, "exported_case_id", case_id)
        db.commit()
        db.refresh(row)
    except SQLAlchemyError as exc:
        db.rollback()
        raise AppError("审核保存失败", status_code=500, code=ErrorCode.INTERNAL_ERROR) from exc
    return {
        "bad_case": row.to_dict(),
        "exported_case_id": case_id,
        "export_path": str(export_path),
    }


def list_escalations_admin(
    db: Session, *, status: str | None = None, limit: int = 50, offset: int = 0
) -> dict:
    normalized_status: str | None = None
    if status and status != "all":
        normalized_status = status.strip().lower()
        if normalized_status not in ESCALATION_STATUSES:
            raise AppError(
                "status 只能是 pending_manual/in_progress/closed/all",
                status_code=400,
                code=ErrorCode.BAD_REQUEST,
            )
    rows = repo.list_escalations(db, status=normalized_status, limit=limit, offset=offset)
    total = repo.count_escalations(db, status=normalized_status)
    return {
        "items": [row.to_dict() for row in rows],
        "total": total,
        "limit": limit,
        "offset": offset,
    }


def update_escalation_status(
    db: Session, escalation_id: int, payload: EscalationStatusUpdate
) -> dict:
    row = repo.get_escalation(db, escalation_id)
    if row is None:
        raise AppError("人工售后申请不存在", status_code=404, code=ErrorCode.NOT_FOUND)
    if payload.status not in ESCALATION_STATUSES:
        raise AppError("非法的人工售后状态", status_code=400, code=ErrorCode.BAD_REQUEST)
    try:
        repo.touch_escalation(row, status=payload.status, now=utcnow_naive())
        db.commit()
        db.refresh(row)
    except SQLAlchemyError as exc:
        db.rollback()
        raise AppError("更新人工售后状态失败", status_code=500, code=ErrorCode.INTERNAL_ERROR) from exc
    return row.to_dict()


def _rate(numerator: int, denominator: int) -> float:
    return round(numerator / denominator, 6) if denominator > 0 else 0.0


def business_metrics(db: Session) -> dict:
    """业务指标与口径（空数据返回 0/0.0，不除零）。

    口径：
    - self_repair_resolution_rate = resolved / feedback_total；
    - manual_escalation_rate = manual_escalation_count / feedback_total；
    - escalation_accuracy：人工转交申请中满足高风险条件（safety_level=red 或
      evidence_status=insufficient）的比例，用于衡量人工资源是否用在需要升级的案例上；
    - bad_case_approval_rate = approved / (approved + rejected)（仅已审核候选）。
    """
    feedback_total = repo.count_feedback(db)
    resolved = repo.count_feedback_by_rating(db, "resolved")
    unresolved = repo.count_feedback_by_rating(db, "unresolved")

    escalations = repo.list_all_escalations(db)
    escalation_count = len(escalations)
    eligible = sum(
        1
        for e in escalations
        if (e.safety_level or "") == "red" or (e.evidence_status or "") == "insufficient"
    )
    bad_counts = repo.count_bad_cases_by_status(db)
    reviewed = bad_counts.get("approved", 0) + bad_counts.get("rejected", 0)

    return {
        "feedback_total": feedback_total,
        "resolved_count": resolved,
        "unresolved_count": unresolved,
        "self_repair_resolution_rate": _rate(resolved, feedback_total),
        "manual_escalation_count": escalation_count,
        "manual_escalation_rate": _rate(escalation_count, feedback_total),
        "escalation_accuracy": _rate(eligible, escalation_count),
        "bad_case_pending": bad_counts.get("pending", 0),
        "bad_case_approved": bad_counts.get("approved", 0),
        "bad_case_rejected": bad_counts.get("rejected", 0),
        "bad_case_approval_rate": _rate(bad_counts.get("approved", 0), reviewed),
        "formulas": {
            "self_repair_resolution_rate": "resolved / feedback_total (0 when feedback_total=0)",
            "manual_escalation_rate": "manual_escalation_count / feedback_total (0 when feedback_total=0)",
            "escalation_accuracy": (
                "escalations with safety_level=red or evidence_status=insufficient / manual_escalation_count "
                "(0 when no escalations)"
            ),
            "bad_case_approval_rate": "bad_case_approved / (bad_case_approved + bad_case_rejected) (0 when none reviewed)",
        },
    }
