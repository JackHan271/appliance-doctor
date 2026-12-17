"""add user_id columns to appliances and repair_history for user isolation

Revision ID: 20261216_0002
Revises: 20261216_0001
Create Date: 2026-12-16

说明：P0-B05 用户隔离。两列均可空以兼容旧数据；旧数据无归属，新用户查不到。
"""
from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "20261216_0002"
down_revision: str | None = "20261216_0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _tables() -> tuple[str, ...]:
    return ("appliances", "repair_history")


def upgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    for table in _tables():
        columns = {c["name"] for c in inspector.get_columns(table)}
        indexes = {i["name"] for i in inspector.get_indexes(table)}
        index_name = f"ix_{table}_user_id"
        if "user_id" in columns and index_name in indexes:
            continue
        with op.batch_alter_table(table) as batch:
            if "user_id" not in columns:
                batch.add_column(sa.Column("user_id", sa.String(), nullable=True))
            if index_name not in indexes:
                batch.create_index(index_name, ["user_id"])


def downgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    for table in _tables():
        columns = {c["name"] for c in inspector.get_columns(table)}
        indexes = {i["name"] for i in inspector.get_indexes(table)}
        index_name = f"ix_{table}_user_id"
        if "user_id" not in columns and index_name not in indexes:
            continue
        with op.batch_alter_table(table) as batch:
            if index_name in indexes:
                batch.drop_index(index_name)
            if "user_id" in columns:
                batch.drop_column("user_id")
