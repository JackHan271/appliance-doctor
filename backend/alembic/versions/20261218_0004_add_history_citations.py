"""add citations column to repair_history

Revision ID: 20261218_0004
Revises: 20261216_0003
Create Date: 2026-12-18

说明：引用来源从聊天诊断卡片压缩迁移到维修历史详情中，持久化在
repair_history.citations（JSON 文本）；旧记录为空，不影响既有接口返回形状。
"""
from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "20261218_0004"
down_revision: str | None = "20261216_0003"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    cols = {c["name"] for c in inspector.get_columns("repair_history")}
    if "citations" not in cols:
        op.add_column("repair_history", sa.Column("citations", sa.Text(), nullable=True))


def downgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    cols = {c["name"] for c in inspector.get_columns("repair_history")}
    if "citations" in cols:
        with op.batch_alter_table("repair_history") as batch:
            batch.drop_column("citations")
