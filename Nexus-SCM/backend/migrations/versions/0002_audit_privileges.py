"""收紧审计表权限：应用账号只可追加与查询，不可改写或删除。

Revision ID: 0002_audit_privileges
Revises: 0001_initial
Create Date: 2026-12-20
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0002_audit_privileges"
down_revision: str | None = "0001_initial"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

APP_ROLE = "nexus_app"
READONLY_ROLE = "nexus_readonly"


def _role_exists(role: str) -> bool:
    from sqlalchemy import text

    count = op.get_bind().execute(
        text("SELECT count(*) FROM pg_roles WHERE rolname = :r"), {"r": role}
    ).scalar_one()
    return bool(count)


def upgrade() -> None:
    if _role_exists(APP_ROLE):
        op.execute(f"REVOKE UPDATE, DELETE, TRUNCATE ON gov.audit FROM {APP_ROLE}")
    if _role_exists(READONLY_ROLE):
        op.execute(f"REVOKE INSERT, UPDATE, DELETE, TRUNCATE ON gov.audit FROM {READONLY_ROLE}")


def downgrade() -> None:
    if _role_exists(APP_ROLE):
        op.execute(f"GRANT UPDATE, DELETE ON gov.audit TO {APP_ROLE}")
