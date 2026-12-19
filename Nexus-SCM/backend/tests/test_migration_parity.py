"""迁移与设计基线的一致性校验。

迁移产物必须与 docs/Nexus-SCM.sql 等效：88 张表、租户行策略、约束、索引、
触发器与函数完全一致。设计基线不得被迁移悄悄改写。
"""

from __future__ import annotations

import re
from pathlib import Path

from sqlalchemy import text
from sqlalchemy.engine import Engine

PROJECT_ROOT = Path(__file__).resolve().parents[2]
BASELINE_SQL = PROJECT_ROOT / "docs" / "Nexus-SCM.sql"
MIGRATION_SQL = PROJECT_ROOT / "backend" / "migrations" / "sql" / "0001_initial.sql"

EXPECTED_TABLES = 88
SCHEMAS = ("buy", "plan", "logi", "risk", "decide", "fin", "ai", "gov")


def _normalize(sql: str) -> list[str]:
    """去掉注释与空行，按语句切分后比较。"""
    without_block = re.sub(r"/\*.*?\*/", "", sql, flags=re.S)
    lines = [
        line.strip()
        for line in without_block.splitlines()
        if line.strip() and not line.strip().startswith("--")
    ]
    return lines


def test_migration_sql_matches_design_baseline() -> None:
    """迁移 DDL 必须与设计基线逐行等价。"""
    baseline = _normalize(BASELINE_SQL.read_text(encoding="utf8"))
    migration = _normalize(MIGRATION_SQL.read_text(encoding="utf8"))
    # 基线多出的只有事务包裹语句。
    baseline_body = [line for line in baseline if line not in ("BEGIN;", "COMMIT;")]
    assert migration == baseline_body


def test_baseline_declares_88_tables_and_tenant_policy() -> None:
    sql = BASELINE_SQL.read_text(encoding="utf8")
    tables = re.findall(r"CREATE TABLE ([\w.]+)", sql)
    assert len(tables) == EXPECTED_TABLES
    assert len(set(tables)) == EXPECTED_TABLES
    policies = re.findall(r"CREATE POLICY tenant_boundary ON ([\w.]+)", sql)
    assert set(policies) == set(tables)


def test_migrated_database_has_all_tables_and_tenant_policies(migrated_database: Engine) -> None:
    with migrated_database.connect() as conn:
        tables = {
            row[0]
            for row in conn.execute(
                text(
                    """
                    SELECT table_schema || '.' || table_name
                    FROM information_schema.tables
                    WHERE table_schema = ANY(:schemas) AND table_type = 'BASE TABLE'
                    """
                ),
                {"schemas": list(SCHEMAS)},
            )
        }
        assert len(tables) == EXPECTED_TABLES

        enabled = {
            row[0]
            for row in conn.execute(
                text(
                    """
                    SELECT n.nspname || '.' || c.relname
                    FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
                    WHERE c.relrowsecurity AND c.relforcerowsecurity
                      AND n.nspname = ANY(:schemas)
                    """
                ),
                {"schemas": list(SCHEMAS)},
            )
        }
        assert enabled == tables

        policies = {
            row[0]
            for row in conn.execute(
                text(
                    """
                    SELECT schemaname || '.' || tablename
                    FROM pg_policies WHERE policyname = 'tenant_boundary'
                    """
                )
            )
        }
        assert policies == tables


def test_migrated_database_has_triggers_and_functions(migrated_database: Engine) -> None:
    with migrated_database.connect() as conn:
        trigger_count = conn.execute(
            text(
                """
                SELECT count(*) FROM pg_trigger t
                JOIN pg_class c ON c.oid = t.tgrelid
                JOIN pg_namespace n ON n.oid = c.relnamespace
                WHERE NOT t.tgisinternal AND n.nspname = ANY(:schemas)
                """
            ),
            {"schemas": list(SCHEMAS)},
        ).scalar_one()
        assert trigger_count == 101

        functions = {
            row[0]
            for row in conn.execute(
                text(
                    """
                    SELECT n.nspname || '.' || p.proname
                    FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
                    WHERE n.nspname = ANY(:schemas)
                    """
                ),
                {"schemas": list(SCHEMAS)},
            )
        }
        assert functions == {
            "gov.reject_change",
            "gov.bump",
            "gov.seal",
            "decide.guard",
            "decide.flow",
            "logi.accept",
            "logi.protect_receipt",
            "fin.allocate",
            "logi.apply_transfer",
        }


def test_foreign_keys_reference_composite_tenant_keys(migrated_database: Engine) -> None:
    """跨表引用必须带上 tenant_id，避免跨租户串联。"""
    with migrated_database.connect() as conn:
        rows = conn.execute(
            text(
                """
                SELECT conname, conrelid::regclass::text
                FROM pg_constraint
                WHERE contype = 'f' AND connamespace::regnamespace::text = ANY(:schemas)
                """
            ),
            {"schemas": list(SCHEMAS)},
        ).all()
        assert rows, "应存在外键约束"
        # 每个外键的列数必须大于 1，即包含 tenant_id。
        multi = conn.execute(
            text(
                """
                SELECT count(*) FROM pg_constraint
                WHERE contype = 'f' AND array_length(conkey, 1) > 1
                """
            )
        ).scalar_one()
        single = conn.execute(
            text("SELECT count(*) FROM pg_constraint WHERE contype = 'f' AND array_length(conkey, 1) = 1")
        ).scalar_one()
        assert single == 0, "存在未包含 tenant_id 的单列外键"
        assert multi > 0
