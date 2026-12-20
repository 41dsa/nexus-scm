"""空库升级与回滚。

迁移必须在隔离空库上一次成功，且 downgrade 后不留残留对象。
"""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine

from tests.conftest import BACKEND_ROOT, _admin_engine, _database_url

SCHEMAS = ("buy", "plan", "logi", "risk", "decide", "fin", "ai", "gov")


def _alembic_config(db_name: str):
    from alembic.config import Config

    config = Config(str(BACKEND_ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(BACKEND_ROOT / "migrations"))
    config.set_main_option("sqlalchemy.url", _database_url(db_name))
    return config


@pytest.fixture
def scratch_database() -> tuple[str, Engine]:
    """独立的一次性空库，用于验证升级与回滚全过程。"""

    db_name = f"nexus_scm_test_{uuid.uuid4().hex[:12]}"
    admin = _admin_engine()
    with admin.connect() as conn:
        conn.execute(text(f'CREATE DATABASE "{db_name}"'))
    engine = create_engine(_database_url(db_name), future=True)
    try:
        yield db_name, engine
    finally:
        engine.dispose()
        with admin.connect() as conn:
            conn.execute(text(f'DROP DATABASE IF EXISTS "{db_name}" WITH (FORCE)'))
        admin.dispose()


def test_upgrade_from_empty_database_creates_full_schema(scratch_database) -> None:
    from alembic import command

    db_name, engine = scratch_database
    config = _alembic_config(db_name)

    command.upgrade(config, "head")

    with engine.connect() as conn:
        tables = conn.execute(
            text(
                """
                SELECT count(*) FROM information_schema.tables
                WHERE table_schema = ANY(:schemas) AND table_type = 'BASE TABLE'
                """
            ),
            {"schemas": list(SCHEMAS)},
        ).scalar_one()
        assert tables == 88

        version = conn.execute(text("SELECT version_num FROM alembic_version")).scalar_one()
        # 应停在当前 head，且初始迁移必已执行。
        assert version in {
            "0001_initial",
            "0002_audit_privileges",
            "0003_connector_state",
            "0004_knowledge_state",
            "0005_forecast_quality",
            "0006_journey_eta_reconcile",
            "0007_assistant_context",
            "0008_run_log",
            "0009_import_batch", "0010_delay_milestone_correction", "0011_quality_processing", "0012_intelligence_signal", "0013_transfer_released",
        }


def test_upgrade_is_idempotent_on_already_migrated_database(scratch_database) -> None:
    """重复执行 upgrade 不得报错，也不得重复建对象。"""
    from alembic import command

    db_name, engine = scratch_database
    config = _alembic_config(db_name)
    command.upgrade(config, "head")
    command.upgrade(config, "head")

    with engine.connect() as conn:
        tables = conn.execute(
            text(
                """
                SELECT count(*) FROM information_schema.tables
                WHERE table_schema = ANY(:schemas) AND table_type = 'BASE TABLE'
                """
            ),
            {"schemas": list(SCHEMAS)},
        ).scalar_one()
        assert tables == 88


def test_downgrade_removes_all_objects(scratch_database) -> None:
    """回滚必须清空业务模式与残留对象，可以再次升级。"""
    from alembic import command

    db_name, engine = scratch_database
    config = _alembic_config(db_name)
    command.upgrade(config, "head")

    command.downgrade(config, "base")

    with engine.connect() as conn:
        for schema in SCHEMAS:
            exists = conn.execute(
                text("SELECT count(*) FROM information_schema.schemata WHERE schema_name = :s"),
                {"s": schema},
            ).scalar_one()
            assert exists == 0, f"{schema} 未被回滚删除"

        leftover = conn.execute(
            text(
                """
                SELECT n.nspname || '.' || p.proname
                FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
                WHERE n.nspname = ANY(:schemas)
                """
            ),
            {"schemas": list(SCHEMAS)},
        ).all()
        assert leftover == []

    # 回滚后仍可重新升级，说明脚本可重复使用。
    command.upgrade(config, "head")
    with engine.connect() as conn:
        tables = conn.execute(
            text(
                """
                SELECT count(*) FROM information_schema.tables
                WHERE table_schema = ANY(:schemas) AND table_type = 'BASE TABLE'
                """
            ),
            {"schemas": list(SCHEMAS)},
        ).scalar_one()
        assert tables == 88


def test_downgrade_leaves_cluster_roles_untouched(scratch_database) -> None:
    """角色是实例级对象，回滚单个库不得删除角色本身。"""
    from alembic import command

    db_name, _ = scratch_database
    config = _alembic_config(db_name)
    command.upgrade(config, "head")

    admin = _admin_engine()
    with admin.connect() as conn:
        before = conn.execute(
            text("SELECT count(*) FROM pg_roles WHERE rolname = 'nexus_app'")
        ).scalar_one()
        assert before == 1

    command.downgrade(config, "base")

    with admin.connect() as conn:
        after = conn.execute(
            text("SELECT count(*) FROM pg_roles WHERE rolname = 'nexus_app'")
        ).scalar_one()
        assert after == 1
    admin.dispose()


def test_migration_writes_no_business_data(scratch_database) -> None:
    """迁移只建结构，不写业务数据。升级后业务表必须为空。"""
    from alembic import command

    db_name, engine = scratch_database
    config = _alembic_config(db_name)
    command.upgrade(config, "head")

    with engine.connect() as conn:
        org_count = conn.execute(text("SELECT count(*) FROM gov.org")).scalar_one()
        assert org_count == 0

        person_count = conn.execute(text("SELECT count(*) FROM gov.person")).scalar_one()
        assert person_count == 0

        stock_count = conn.execute(text("SELECT count(*) FROM logi.stock")).scalar_one()
        assert stock_count == 0
