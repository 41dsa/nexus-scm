"""租户隔离反例。

行策略只管租户。服务层必须自行校验组织、动作与字段，但数据库层必须
保证一个租户看不到、也写不进另一个租户的数据。
"""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import text
from sqlalchemy.engine import Engine
from sqlalchemy.exc import DBAPIError

SCHEMAS = ("buy", "plan", "logi", "risk", "decide", "fin", "ai", "gov")


def _set_tenant(conn, tenant_id: uuid.UUID) -> None:
    conn.execute(
        text("SELECT set_config('app.tenant_id', :t, false)"),
        {"t": str(tenant_id)},
    )


def _insert_org(conn, tenant_id: uuid.UUID, legal_no: str) -> uuid.UUID:
    row = conn.execute(
        text(
            """
            INSERT INTO gov.org (tenant_id, legal_no, code, zone, valid_from)
            VALUES (:t, :legal_no, 'C1', 'Asia/Shanghai', now())
            RETURNING id
            """
        ),
        {"t": str(tenant_id), "legal_no": legal_no},
    ).scalar_one()
    return row


def test_tenant_a_cannot_read_tenant_b_rows(app_database: Engine) -> None:
    tenant_a = uuid.uuid4()
    tenant_b = uuid.uuid4()
    with app_database.connect() as conn:
        _set_tenant(conn, tenant_a)
        _insert_org(conn, tenant_a, "LEGAL-A")
        conn.commit()

        _set_tenant(conn, tenant_b)
        _insert_org(conn, tenant_b, "LEGAL-B")
        conn.commit()

        # 切回 A，只能看到自己的组织。
        _set_tenant(conn, tenant_a)
        legal_nos = {row[0] for row in conn.execute(text("SELECT legal_no FROM gov.org"))}
        assert legal_nos == {"LEGAL-A"}

        # 切到 B，只能看到自己的。
        _set_tenant(conn, tenant_b)
        legal_nos = {row[0] for row in conn.execute(text("SELECT legal_no FROM gov.org"))}
        assert legal_nos == {"LEGAL-B"}


def test_write_with_foreign_tenant_id_is_rejected(app_database: Engine) -> None:
    tenant_a = uuid.uuid4()
    tenant_b = uuid.uuid4()
    with app_database.connect() as conn:
        _set_tenant(conn, tenant_a)
        _insert_org(conn, tenant_a, "LEGAL-A")
        conn.commit()

        # 当前会话属于 A，却写入 B 的租户标识，必须被行策略拦下。
        _set_tenant(conn, tenant_a)
        with pytest.raises(DBAPIError) as excinfo:
            _insert_org(conn, tenant_b, "LEGAL-FROM-A")
        assert "row-level security" in str(excinfo.value).lower()


def test_update_cannot_move_row_to_other_tenant(app_database: Engine) -> None:
    """把行改到别的租户必须被拒绝，且原租户归属不变。

    两道防线都要生效：行策略的 WITH CHECK 拒绝跨租户写入，
    gov.bump() 触发器拒绝改写身份列。哪一道先触发都算通过。
    """
    tenant_a = uuid.uuid4()
    tenant_b = uuid.uuid4()
    with app_database.connect() as conn:
        _set_tenant(conn, tenant_a)
        org_id = _insert_org(conn, tenant_a, "LEGAL-A")
        conn.commit()

        with pytest.raises(DBAPIError) as excinfo:
            conn.execute(
                text("UPDATE gov.org SET tenant_id = :t WHERE id = :id"),
                {"t": str(tenant_b), "id": str(org_id)},
            )
        message = str(excinfo.value).lower()
        assert "row-level security" in message or "immutable identity" in message

        conn.rollback()
        remaining = conn.execute(
            text("SELECT tenant_id FROM gov.org WHERE id = :id"), {"id": str(org_id)}
        ).scalar_one()
        assert remaining == tenant_a


def test_delete_outside_tenant_affects_nothing(app_database: Engine) -> None:
    tenant_a = uuid.uuid4()
    tenant_b = uuid.uuid4()
    with app_database.connect() as conn:
        _set_tenant(conn, tenant_a)
        org_a = _insert_org(conn, tenant_a, "LEGAL-A")
        conn.commit()
        _set_tenant(conn, tenant_b)
        org_b = _insert_org(conn, tenant_b, "LEGAL-B")
        conn.commit()

        _set_tenant(conn, tenant_a)
        conn.execute(text("DELETE FROM gov.org"))
        conn.commit()

        _set_tenant(conn, tenant_b)
        remaining = {row[0] for row in conn.execute(text("SELECT legal_no FROM gov.org"))}
        assert remaining == {"LEGAL-B"}
        assert org_b is not None
        assert org_a is not None


def test_tenant_without_setting_is_denied(app_database: Engine) -> None:
    """没有设置 app.tenant_id 时，行策略不得放行任何行。"""
    with app_database.connect() as conn:
        conn.execute(text("SELECT set_config('app.tenant_id', '', false)"))
        count = conn.execute(text("SELECT count(*) FROM gov.org")).scalar_one()
        assert count == 0


def test_every_table_is_covered_by_tenant_policy(migrated_database: Engine) -> None:
    """漏配行策略的表必须为零。"""
    with migrated_database.connect() as conn:
        missing = conn.execute(
            text(
                """
                SELECT n.nspname || '.' || c.relname
                FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
                WHERE c.relkind = 'r' AND n.nspname = ANY(:schemas)
                  AND NOT c.relrowsecurity
                """
            ),
            {"schemas": list(SCHEMAS)},
        ).all()
        assert missing == []

        not_forced = conn.execute(
            text(
                """
                SELECT n.nspname || '.' || c.relname
                FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
                WHERE c.relkind = 'r' AND n.nspname = ANY(:schemas)
                  AND c.relrowsecurity AND NOT c.relforcerowsecurity
                """
            ),
            {"schemas": list(SCHEMAS)},
        ).all()
        assert not_forced == []


def test_design_checks_script_passes_on_migrated_database(migrated_database: Engine) -> None:
    """docs/Nexus-Checks.sql 在迁移产物上必须全部通过。"""
    from tests.conftest import run_sql_file

    run_sql_file(migrated_database, "docs/Nexus-Checks.sql")
