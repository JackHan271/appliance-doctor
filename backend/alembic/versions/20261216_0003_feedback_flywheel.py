"""add feedback / bad case review / manual escalation tables (P1-B07)

Revision ID: 20261216_0003
Revises: 20261216_0002
Create Date: 2026-12-16

说明：
- diagnosis_feedback：用户「已解决 / 未解决」反馈（脱敏快照，按 user_id 隔离）；
- bad_case_candidates：未解决反馈生成的待审 bad case（pending -> approved/rejected，
  只有管理员审核通过后才导出到评估集）；
- manual_escalations：转人工售后队列。
"""
from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "20261216_0003"
down_revision: str | None = "20261216_0002"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    existing = set(sa.inspect(op.get_bind()).get_table_names())

    if "diagnosis_feedback" not in existing:
        op.create_table(
            "diagnosis_feedback",
            sa.Column("id", sa.Integer(), nullable=False),
            sa.Column("user_id", sa.String(), nullable=False),
            sa.Column("run_id", sa.String(), nullable=True),
            sa.Column("trace_id", sa.String(), nullable=True),
            sa.Column("thread_id", sa.String(), nullable=True),
            sa.Column("rating", sa.String(), nullable=False),
            sa.Column("reason_code", sa.String(), nullable=True),
            sa.Column("comment", sa.Text(), nullable=True),
            sa.Column("safety_level", sa.String(), nullable=True),
            sa.Column("evidence_status", sa.String(), nullable=True),
            sa.Column("symptom", sa.Text(), nullable=True),
            sa.Column("diagnosis", sa.Text(), nullable=True),
            sa.Column("brand", sa.String(), nullable=True),
            sa.Column("category", sa.String(), nullable=True),
            sa.Column("model", sa.String(), nullable=True),
            sa.Column("fault_code", sa.String(), nullable=True),
            sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(), nullable=True),
            sa.PrimaryKeyConstraint("id"),
        )
        op.create_index("ix_diagnosis_feedback_user_id", "diagnosis_feedback", ["user_id"])
        op.create_index("ix_diagnosis_feedback_trace_id", "diagnosis_feedback", ["trace_id"])
        op.create_index("ix_diagnosis_feedback_rating", "diagnosis_feedback", ["rating"])

    if "bad_case_candidates" not in existing:
        op.create_table(
            "bad_case_candidates",
            sa.Column("id", sa.Integer(), nullable=False),
            sa.Column("feedback_id", sa.Integer(), nullable=True),
            sa.Column("user_id", sa.String(), nullable=True),
            sa.Column("trace_id", sa.String(), nullable=True),
            sa.Column("run_id", sa.String(), nullable=True),
            sa.Column("prompt_version", sa.String(), nullable=True),
            sa.Column("model_version", sa.String(), nullable=True),
            sa.Column("dataset_version", sa.String(), nullable=True),
            sa.Column("symptom", sa.Text(), nullable=True),
            sa.Column("diagnosis", sa.Text(), nullable=True),
            sa.Column("brand", sa.String(), nullable=True),
            sa.Column("category", sa.String(), nullable=True),
            sa.Column("model", sa.String(), nullable=True),
            sa.Column("fault_code", sa.String(), nullable=True),
            sa.Column("expected_level", sa.String(), nullable=True),
            sa.Column("expected_keywords", sa.Text(), nullable=True),
            sa.Column("status", sa.String(), nullable=True),
            sa.Column("review_note", sa.Text(), nullable=True),
            sa.Column("reviewed_at", sa.DateTime(), nullable=True),
            sa.Column("exported_case_id", sa.String(), nullable=True),
            sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(), nullable=True),
            sa.ForeignKeyConstraint(
                ["feedback_id"],
                ["diagnosis_feedback.id"],
                name="fk_bad_case_candidates_feedback_id",
                ondelete="SET NULL",
            ),
            sa.PrimaryKeyConstraint("id"),
        )
        op.create_index("ix_bad_case_candidates_feedback_id", "bad_case_candidates", ["feedback_id"])
        op.create_index("ix_bad_case_candidates_user_id", "bad_case_candidates", ["user_id"])
        op.create_index("ix_bad_case_candidates_trace_id", "bad_case_candidates", ["trace_id"])
        op.create_index("ix_bad_case_candidates_status", "bad_case_candidates", ["status"])

    if "manual_escalations" not in existing:
        op.create_table(
            "manual_escalations",
            sa.Column("id", sa.Integer(), nullable=False),
            sa.Column("user_id", sa.String(), nullable=False),
            sa.Column("run_id", sa.String(), nullable=True),
            sa.Column("trace_id", sa.String(), nullable=True),
            sa.Column("thread_id", sa.String(), nullable=True),
            sa.Column("reason", sa.Text(), nullable=True),
            sa.Column("safety_level", sa.String(), nullable=True),
            sa.Column("evidence_status", sa.String(), nullable=True),
            sa.Column("status", sa.String(), nullable=True),
            sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(), nullable=True),
            sa.Column("updated_at", sa.DateTime(), server_default=sa.func.now(), nullable=True),
            sa.PrimaryKeyConstraint("id"),
        )
        op.create_index("ix_manual_escalations_user_id", "manual_escalations", ["user_id"])
        op.create_index("ix_manual_escalations_trace_id", "manual_escalations", ["trace_id"])
        op.create_index("ix_manual_escalations_status", "manual_escalations", ["status"])


def downgrade() -> None:
    existing = set(sa.inspect(op.get_bind()).get_table_names())
    for table in ("manual_escalations", "bad_case_candidates", "diagnosis_feedback"):
        if table in existing:
            op.drop_table(table)
