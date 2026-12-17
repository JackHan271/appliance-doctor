"""产品反馈、bad case 待审池、人工售后队列的数据访问（P1-B07）。"""
from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import func
from sqlalchemy.orm import Session

from ..db import BadCaseCandidate, DiagnosisFeedback, ManualEscalation


# ---------------------------------------------------------------- feedback
def add_feedback(db: Session, **fields: object) -> DiagnosisFeedback:
    row = DiagnosisFeedback(**fields)
    db.add(row)
    return row


def get_feedback(db: Session, feedback_id: int) -> DiagnosisFeedback | None:
    return db.get(DiagnosisFeedback, feedback_id)


def list_feedback_by_user(
    db: Session, user_id: str, *, limit: int = 20, offset: int = 0
) -> list[DiagnosisFeedback]:
    query = (
        db.query(DiagnosisFeedback)
        .filter(DiagnosisFeedback.user_id == user_id)
        .order_by(DiagnosisFeedback.id.desc())
    )
    if offset:
        query = query.offset(offset)
    return list(query.limit(limit).all())


def count_feedback(db: Session) -> int:
    return int(db.query(func.count(DiagnosisFeedback.id)).scalar() or 0)


def count_feedback_by_rating(db: Session, rating: str) -> int:
    return int(
        db.query(func.count(DiagnosisFeedback.id))
        .filter(DiagnosisFeedback.rating == rating)
        .scalar()
        or 0
    )


# ---------------------------------------------------------------- bad cases
def add_bad_case(db: Session, **fields: object) -> BadCaseCandidate:
    row = BadCaseCandidate(status="pending", **fields)
    db.add(row)
    return row


def get_bad_case(db: Session, bad_case_id: int) -> BadCaseCandidate | None:
    return db.get(BadCaseCandidate, bad_case_id)


def list_bad_cases(
    db: Session,
    *,
    status: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> list[BadCaseCandidate]:
    query = db.query(BadCaseCandidate)
    if status:
        query = query.filter(BadCaseCandidate.status == status)
    query = query.order_by(BadCaseCandidate.id.desc())
    if offset:
        query = query.offset(offset)
    return list(query.limit(limit).all())


def count_bad_cases(db: Session, *, status: str | None = None) -> int:
    query = db.query(func.count(BadCaseCandidate.id))
    if status:
        query = query.filter(BadCaseCandidate.status == status)
    return int(query.scalar() or 0)


def count_bad_cases_by_status(db: Session) -> dict[str, int]:
    rows: Any = (
        db.query(BadCaseCandidate.status, func.count(BadCaseCandidate.id))
        .group_by(BadCaseCandidate.status)
        .all()
    )
    counts = {"pending": 0, "approved": 0, "rejected": 0}
    for status_value, count in rows:
        counts[str(status_value or "pending")] = int(count or 0)
    return counts


# ---------------------------------------------------------------- escalations
def add_escalation(db: Session, **fields: object) -> ManualEscalation:
    row = ManualEscalation(status="pending_manual", **fields)
    db.add(row)
    return row


def get_escalation(db: Session, escalation_id: int) -> ManualEscalation | None:
    return db.get(ManualEscalation, escalation_id)


def list_escalations(
    db: Session,
    *,
    status: str | None = None,
    user_id: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> list[ManualEscalation]:
    query = db.query(ManualEscalation)
    if status:
        query = query.filter(ManualEscalation.status == status)
    if user_id is not None:
        query = query.filter(ManualEscalation.user_id == user_id)
    query = query.order_by(ManualEscalation.id.desc())
    if offset:
        query = query.offset(offset)
    return list(query.limit(limit).all())


def count_escalations(db: Session, *, status: str | None = None, user_id: str | None = None) -> int:
    query = db.query(func.count(ManualEscalation.id))
    if status:
        query = query.filter(ManualEscalation.status == status)
    if user_id is not None:
        query = query.filter(ManualEscalation.user_id == user_id)
    return int(query.scalar() or 0)


def list_all_escalations(db: Session) -> list[ManualEscalation]:
    return list(db.query(ManualEscalation).all())


def touch_escalation(row: ManualEscalation, *, status: str, now: datetime) -> None:
    setattr(row, "status", status)
    setattr(row, "updated_at", now)
