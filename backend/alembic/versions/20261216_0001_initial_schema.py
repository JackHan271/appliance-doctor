"""initial schema: appliances / repair_history / user_memory

Revision ID: 20261216_0001
Revises:
Create Date: 2026-12-16

说明：这是项目的基线迁移。除了新库建表，也兼容此前由 `Base.metadata.create_all`
建过表、但没有 alembic_version 的旧库：已存在的表只补齐新增列、外键、唯一约束
与索引，不重建、不丢旧数据（旧库若 user_memory 已有重复的 (user_id, key) 记录，
加唯一约束前需先人工去重）。
"""
from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "20261216_0001"
down_revision: str | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _has_unique(table: str, columns: list[str]) -> bool:
    inspector = sa.inspect(op.get_bind())
    target = set(columns)
    for uc in inspector.get_unique_constraints(table):
        if set(uc.get("column_names") or []) == target:
            return True
    for ix in inspector.get_indexes(table):
        if ix.get("unique") and set(ix.get("column_names") or []) == target:
            return True
    return False


def _upgrade_repair_history() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    cols = {c["name"] for c in inspector.get_columns("repair_history")}
    indexes = {i["name"] for i in inspector.get_indexes("repair_history")}
    fks = inspector.get_foreign_keys("repair_history")
    has_fk = any(set(fk.get("constrained_columns") or []) == {"appliance_id"} for fk in fks)
    if "appliance_id" in cols and has_fk and "ix_repair_history_appliance_id" in indexes:
        return
    with op.batch_alter_table("repair_history") as batch:
        if "appliance_id" not in cols:
            batch.add_column(sa.Column("appliance_id", sa.Integer(), nullable=True))
        if not has_fk:
            batch.create_foreign_key(
                "fk_repair_history_appliance_id",
                "appliances",
                ["appliance_id"],
                ["id"],
                ondelete="SET NULL",
            )
        if "ix_repair_history_appliance_id" not in indexes:
            batch.create_index("ix_repair_history_appliance_id", ["appliance_id"])


def _upgrade_user_memory() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    indexes = {i["name"] for i in inspector.get_indexes("user_memory")}
    needs_unique = not _has_unique("user_memory", ["user_id", "key"])
    needs_index = "ix_user_memory_user_id" not in indexes
    if not needs_unique and not needs_index:
        return
    with op.batch_alter_table("user_memory") as batch:
        if needs_unique:
            batch.create_unique_constraint(
                "uq_user_memory_user_id_key", ["user_id", "key"]
            )
        if needs_index:
            batch.create_index("ix_user_memory_user_id", ["user_id"])


def upgrade() -> None:
    existing = set(sa.inspect(op.get_bind()).get_table_names())

    if "appliances" not in existing:
        op.create_table(
            "appliances",
            sa.Column("id", sa.Integer(), nullable=False),
            sa.Column("brand", sa.String(), nullable=False),
            sa.Column("model", sa.String(), nullable=False),
            sa.Column("category", sa.String(), nullable=True),
            sa.Column("category_en", sa.String(), nullable=True),
            sa.Column("purchase_date", sa.String(), nullable=True),
            sa.Column("warranty", sa.String(), nullable=True),
            sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(), nullable=True),
            sa.PrimaryKeyConstraint("id"),
        )

    if "repair_history" not in existing:
        op.create_table(
            "repair_history",
            sa.Column("id", sa.Integer(), nullable=False),
            sa.Column("brand", sa.String(), nullable=False),
            sa.Column("model", sa.String(), nullable=True),
            sa.Column("level", sa.String(), nullable=True),
            sa.Column("issue", sa.String(), nullable=True),
            sa.Column("detail", sa.String(), nullable=True),
            sa.Column("appliance_id", sa.Integer(), nullable=True),
            sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(), nullable=True),
            sa.ForeignKeyConstraint(
                ["appliance_id"],
                ["appliances.id"],
                name="fk_repair_history_appliance_id",
                ondelete="SET NULL",
            ),
            sa.PrimaryKeyConstraint("id"),
        )
        op.create_index(
            "ix_repair_history_appliance_id", "repair_history", ["appliance_id"]
        )
    else:
        _upgrade_repair_history()

    if "user_memory" not in existing:
        op.create_table(
            "user_memory",
            sa.Column("id", sa.Integer(), nullable=False),
            sa.Column("user_id", sa.String(), nullable=False),
            sa.Column("key", sa.String(), nullable=False),
            sa.Column("value", sa.String(), nullable=False),
            sa.Column("category", sa.String(), nullable=True),
            sa.Column("updated_at", sa.DateTime(), server_default=sa.func.now(), nullable=True),
            sa.PrimaryKeyConstraint("id"),
            sa.UniqueConstraint("user_id", "key", name="uq_user_memory_user_id_key"),
        )
        op.create_index("ix_user_memory_user_id", "user_memory", ["user_id"])
    else:
        _upgrade_user_memory()


def downgrade() -> None:
    existing = set(sa.inspect(op.get_bind()).get_table_names())
    for table in ("repair_history", "user_memory", "appliances"):
        if table in existing:
            op.drop_table(table)
