"""初始迁移：88 张业务表、租户行策略、约束、触发器与函数。

Revision ID: 0001_initial
Revises:
Create Date: 2026-12-20

设计基线 docs/Nexus-SCM.sql 是只读参考，不与本迁移在同一个库重复执行。
两者结构一致性由 tests/test_migration_parity.py 校验。

角色是实例级对象，不由本迁移创建或删除；迁移只在角色已存在时授予权限。
角色的创建见 backend/scripts/bootstrap_roles.sql。
"""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

from alembic import op
from sqlalchemy import text

revision: str = "0001_initial"
down_revision: str | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

SQL_PATH = Path(__file__).resolve().parents[1] / "sql" / "0001_initial.sql"

SCHEMAS = ("buy", "plan", "logi", "risk", "decide", "fin", "ai", "gov")

APP_ROLE = "nexus_app"
READONLY_ROLE = "nexus_readonly"


def upgrade() -> None:
    ddl = SQL_PATH.read_text(encoding="utf8")
    op.execute(ddl)
    _grant_roles()


def downgrade() -> None:
    # 触发器、函数与策略随模式一起删除；先删模式再删残留的公共对象。
    for schema in SCHEMAS:
        op.execute(f"DROP SCHEMA IF EXISTS {schema} CASCADE")
    op.execute(
        """
        DO $$
        DECLARE r record;
        BEGIN
          FOR r IN SELECT p.oid::regprocedure AS sig
                   FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
                   WHERE n.nspname NOT IN ('pg_catalog', 'information_schema', 'public')
          LOOP
            EXECUTE format('DROP FUNCTION IF EXISTS %s CASCADE', r.sig);
          END LOOP;
        END $$;
        """
    )


def _role_exists(role: str) -> bool:
    count = op.get_bind().execute(
        text("SELECT count(*) FROM pg_roles WHERE rolname = :r"), {"r": role}
    ).scalar_one()
    return bool(count)


def _grant_roles() -> None:
    """给受限应用账号授予业务模式的读写权限。

    应用账号不是超级用户，也不绕过行策略；只对业务模式有读写权限。
    口令不写在这里，由部署环境用 ALTER ROLE 单独设置。
    角色尚未创建时跳过授权，部署流程先执行 backend/scripts/bootstrap_roles.sql。
    """
    if not _role_exists(APP_ROLE):
        return

    for schema in SCHEMAS:
        op.execute(f"GRANT USAGE ON SCHEMA {schema} TO {APP_ROLE}")
    op.execute(
        f"""
        GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA
          buy, plan, logi, risk, decide, fin, ai, gov TO {APP_ROLE};
        GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA
          buy, plan, logi, risk, decide, fin, ai, gov TO {APP_ROLE};
        """
    )
    if _role_exists(READONLY_ROLE):
        for schema in SCHEMAS:
            op.execute(f"GRANT USAGE ON SCHEMA {schema} TO {READONLY_ROLE}")
        op.execute(
            """
            GRANT SELECT ON ALL TABLES IN SCHEMA
              buy, plan, logi, risk, decide, fin, ai, gov TO nexus_readonly;
            """
        )
