"""连接器运行状态与最近成功时间。

Revision ID: 0003_connector_state
Revises: 0002_audit_privileges
Create Date: 2026-12-20
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0003_connector_state"
down_revision: str | None = "0002_audit_privileges"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        "ALTER TABLE gov.connector ADD COLUMN state text NOT NULL DEFAULT 'enabled' CHECK (state<>'')"
    )
    op.execute("ALTER TABLE gov.connector ADD COLUMN last_success_at timestamptz")
    op.execute("ALTER TABLE gov.connector ADD COLUMN error_code text")


def downgrade() -> None:
    op.execute("ALTER TABLE gov.connector DROP COLUMN IF EXISTS error_code")
    op.execute("ALTER TABLE gov.connector DROP COLUMN IF EXISTS last_success_at")
    op.execute("ALTER TABLE gov.connector DROP COLUMN IF EXISTS state")
