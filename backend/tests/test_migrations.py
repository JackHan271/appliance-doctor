from __future__ import annotations

from datetime import datetime
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic.config import Config
from sqlalchemy import event
from sqlalchemy.exc import IntegrityError

from alembic import command
from app import db as db_module
from app.config import settings
from app.db import Appliance, RepairHistory, UserMemory

BACKEND_DIR = Path(__file__).resolve().parents[1]


def _sqlite_url(db_path: Path) -> str:
    return f"sqlite:///{db_path.as_posix()}"


def _alembic_config(db_path: Path) -> Config:
    cfg = Config(str(BACKEND_DIR / "alembic.ini"))
    cfg.set_main_option("script_location", str(BACKEND_DIR / "alembic"))
    cfg.attributes["sqlalchemy_url"] = _sqlite_url(db_path)
    return cfg


def _engine(db_path: Path, *, foreign_keys: bool = False) -> sa.Engine:
    engine = sa.create_engine(_sqlite_url(db_path))
    if foreign_keys:
        @event.listens_for(engine, "connect")
        def _enable_sqlite_fk(dbapi_connection: object, _record: object) -> None:
            dbapi_connection.execute("PRAGMA foreign_keys=ON")  # type: ignore[attr-defined]

    return engine


def _table_names(db_path: Path) -> set[str]:
    engine = _engine(db_path)
    try:
        return set(sa.inspect(engine).get_table_names())
    finally:
        engine.dispose()


def test_fresh_upgrade_creates_schema_and_downgrade_removes_tables(tmp_path: Path) -> None:
    db_path = tmp_path / "fresh.db"
    cfg = _alembic_config(db_path)

    command.upgrade(cfg, "head")

    engine = _engine(db_path)
    try:
        inspector = sa.inspect(engine)
        tables = set(inspector.get_table_names())
        assert {"appliances", "repair_history", "user_memory", "alembic_version"} <= tables

        history_cols = {c["name"] for c in inspector.get_columns("repair_history")}
        assert {"id", "brand", "model", "level", "issue", "detail", "appliance_id", "created_at", "user_id"} <= history_cols

        appliance_cols = {c["name"] for c in inspector.get_columns("appliances")}
        assert "user_id" in appliance_cols
        assert "ix_appliances_user_id" in {
            idx["name"] for idx in inspector.get_indexes("appliances")
        }
        assert "ix_repair_history_user_id" in {
            idx["name"] for idx in inspector.get_indexes("repair_history")
        }
        history_user_col = next(
            c for c in inspector.get_columns("repair_history") if c["name"] == "user_id"
        )
        assert history_user_col["nullable"] is True

        history_fks = inspector.get_foreign_keys("repair_history")
        assert any(
            fk["constrained_columns"] == ["appliance_id"]
            and fk["referred_table"] == "appliances"
            and fk["referred_columns"] == ["id"]
            and (fk.get("options") or {}).get("ondelete") == "SET NULL"
            for fk in history_fks
        )
        assert "ix_repair_history_appliance_id" in {
            idx["name"] for idx in inspector.get_indexes("repair_history")
        }

        memory_unique = inspector.get_unique_constraints("user_memory")
        assert any(
            set(uc["column_names"]) == {"user_id", "key"} for uc in memory_unique
        ), memory_unique
        assert "ix_user_memory_user_id" in {
            idx["name"] for idx in inspector.get_indexes("user_memory")
        }
    finally:
        engine.dispose()

    command.downgrade(cfg, "base")
    assert not {"appliances", "repair_history", "user_memory"} & _table_names(db_path)


def test_user_memory_unique_constraint_rejects_duplicate_key(tmp_path: Path) -> None:
    db_path = tmp_path / "unique.db"
    command.upgrade(_alembic_config(db_path), "head")
    engine = _engine(db_path)
    try:
        with engine.begin() as conn:
            conn.execute(
                sa.text(
                    "INSERT INTO user_memory (id, user_id, key, value, category) "
                    "VALUES (1, 'u1', '品牌', '海尔', 'fact')"
                )
            )
        with pytest.raises(IntegrityError):
            with engine.begin() as conn:
                conn.execute(
                    sa.text(
                        "INSERT INTO user_memory (id, user_id, key, value, category) "
                        "VALUES (2, 'u1', '品牌', '美的', 'fact')"
                    )
                )
        with engine.begin() as conn:
            conn.execute(
                sa.text(
                    "INSERT INTO user_memory (id, user_id, key, value, category) "
                    "VALUES (3, 'u2', '品牌', '西门子', 'fact')"
                )
            )
    finally:
        engine.dispose()


def test_repair_history_fk_sets_null_when_appliance_deleted(tmp_path: Path) -> None:
    db_path = tmp_path / "fk.db"
    command.upgrade(_alembic_config(db_path), "head")
    engine = _engine(db_path, foreign_keys=True)
    try:
        with engine.begin() as conn:
            conn.execute(
                sa.text(
                    "INSERT INTO appliances (id, brand, model, category, category_en) "
                    "VALUES (1, '海尔', 'BCD-470', '冰箱', 'refrigerator')"
                )
            )
            conn.execute(
                sa.text(
                    "INSERT INTO repair_history (id, brand, model, level, issue, detail, appliance_id) "
                    "VALUES (1, '海尔', 'BCD-470', 'green', '不制冷', '测试', 1)"
                )
            )
            conn.execute(sa.text("DELETE FROM appliances WHERE id = 1"))
            appliance_id = conn.execute(
                sa.text("SELECT appliance_id FROM repair_history WHERE id = 1")
            ).scalar_one()
            assert appliance_id is None
    finally:
        engine.dispose()


def test_legacy_schema_upgrade_preserves_data_and_adds_constraints(tmp_path: Path) -> None:
    """模拟旧版本由 create_all 建表的数据库：无 appliance_id、无唯一约束、无 alembic_version。"""
    db_path = tmp_path / "legacy.db"
    engine = _engine(db_path)
    try:
        with engine.begin() as conn:
            conn.execute(
                sa.text(
                    "CREATE TABLE appliances ("
                    "id INTEGER NOT NULL PRIMARY KEY, brand VARCHAR NOT NULL, model VARCHAR NOT NULL, "
                    "category VARCHAR, category_en VARCHAR, purchase_date VARCHAR, warranty VARCHAR, "
                    "created_at DATETIME DEFAULT CURRENT_TIMESTAMP)"
                )
            )
            conn.execute(
                sa.text(
                    "CREATE TABLE repair_history ("
                    "id INTEGER NOT NULL PRIMARY KEY, brand VARCHAR NOT NULL, model VARCHAR, level VARCHAR, "
                    "issue VARCHAR, detail VARCHAR, created_at DATETIME DEFAULT CURRENT_TIMESTAMP)"
                )
            )
            conn.execute(
                sa.text(
                    "CREATE TABLE user_memory ("
                    "id INTEGER NOT NULL PRIMARY KEY, user_id VARCHAR NOT NULL, key VARCHAR NOT NULL, "
                    "value VARCHAR NOT NULL, category VARCHAR, updated_at DATETIME DEFAULT CURRENT_TIMESTAMP)"
                )
            )
            conn.execute(sa.text("CREATE INDEX ix_user_memory_user_id ON user_memory (user_id)"))
            conn.execute(
                sa.text(
                    "INSERT INTO appliances (id, brand, model) VALUES (1, '海尔', 'BCD-470')"
                )
            )
            conn.execute(
                sa.text(
                    "INSERT INTO repair_history (id, brand, model, level, issue, detail) "
                    "VALUES (1, '海尔', 'BCD-470', 'yellow', '结霜', '旧数据')"
                )
            )
            conn.execute(
                sa.text(
                    "INSERT INTO user_memory (id, user_id, key, value, category) "
                    "VALUES (1, 'u1', '品牌', '海尔', 'fact')"
                )
            )
    finally:
        engine.dispose()

    command.upgrade(_alembic_config(db_path), "head")

    engine = _engine(db_path)
    try:
        inspector = sa.inspect(engine)
        cols = {c["name"] for c in inspector.get_columns("repair_history")}
        assert "appliance_id" in cols
        assert any(
            fk["constrained_columns"] == ["appliance_id"]
            and fk["referred_table"] == "appliances"
            for fk in inspector.get_foreign_keys("repair_history")
        )
        assert any(
            set(uc["column_names"]) == {"user_id", "key"}
            for uc in inspector.get_unique_constraints("user_memory")
        )
        with engine.connect() as conn:
            row = conn.execute(
                sa.text("SELECT brand, issue, appliance_id, user_id FROM repair_history WHERE id = 1")
            ).one()
            assert tuple(row) == ("海尔", "结霜", None, None)
            memory_row = conn.execute(
                sa.text("SELECT user_id, key, value FROM user_memory WHERE id = 1")
            ).one()
            assert tuple(memory_row) == ("u1", "品牌", "海尔")
        with pytest.raises(IntegrityError):
            with engine.begin() as conn:
                conn.execute(
                    sa.text(
                        "INSERT INTO user_memory (id, user_id, key, value, category) "
                        "VALUES (2, 'u1', '品牌', '美的', 'fact')"
                    )
                )
    finally:
        engine.dispose()


def test_user_isolation_migration_upgrade_and_downgrade(tmp_path: Path) -> None:
    db_path = tmp_path / "user_isolation.db"
    cfg = _alembic_config(db_path)

    command.upgrade(cfg, "20261216_0001")
    engine = _engine(db_path)
    try:
        inspector = sa.inspect(engine)
        assert "user_id" not in {c["name"] for c in inspector.get_columns("appliances")}
        assert "user_id" not in {c["name"] for c in inspector.get_columns("repair_history")}
    finally:
        engine.dispose()

    command.upgrade(cfg, "head")
    engine = _engine(db_path)
    try:
        inspector = sa.inspect(engine)
        for table in ("appliances", "repair_history"):
            cols = {c["name"]: c for c in inspector.get_columns(table)}
            assert "user_id" in cols
            assert cols["user_id"]["nullable"] is True
            assert f"ix_{table}_user_id" in {
                idx["name"] for idx in inspector.get_indexes(table)
            }
    finally:
        engine.dispose()

    command.downgrade(cfg, "20261216_0001")
    engine = _engine(db_path)
    try:
        inspector = sa.inspect(engine)
        for table in ("appliances", "repair_history"):
            assert "user_id" not in {c["name"] for c in inspector.get_columns(table)}
            assert f"ix_{table}_user_id" not in {
                idx["name"] for idx in inspector.get_indexes(table)
            }
    finally:
        engine.dispose()


def test_init_db_runs_migrations_for_configured_database(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "init.db"
    monkeypatch.setattr(settings, "database_url", _sqlite_url(db_path))

    db_module.init_db()

    assert {"appliances", "repair_history", "user_memory", "alembic_version"} <= _table_names(db_path)


def test_models_to_dict_keep_existing_fields() -> None:
    appliance = Appliance(
        id=1,
        brand="海尔",
        model="BCD-470",
        category="冰箱",
        category_en="refrigerator",
        purchase_date="2025-01-01",
        warranty="2027-01-01",
    )
    appliance_dict = appliance.to_dict()
    assert appliance_dict == {
        "id": 1,
        "brand": "海尔",
        "model": "BCD-470",
        "category": "冰箱",
        "category_en": "refrigerator",
        "date": "2025-01-01",
        "warranty": "2027-01-01",
    }

    created = datetime(2026, 12, 16, 10, 30)
    history = RepairHistory(
        id=2,
        brand="海尔",
        model="BCD-470",
        level="yellow",
        issue="结霜",
        detail="旧数据",
        appliance_id=1,
        created_at=created,
    )
    history_dict = history.to_dict()
    assert history_dict == {
        "id": 2,
        "brand": "海尔",
        "model": "BCD-470",
        "level": "yellow",
        "issue": "结霜",
        "detail": "旧数据",
        "appliance_id": 1,
        "date": "12-16",
    }

    memory = UserMemory(
        id=3,
        user_id="u1",
        key="品牌",
        value="海尔",
        category="fact",
        updated_at=created,
    )
    assert memory.to_dict() == {
        "id": 3,
        "key": "品牌",
        "value": "海尔",
        "category": "fact",
        "updated": "12-16 10:30",
    }
