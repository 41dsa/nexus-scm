"""AI 助手：会话上下文、轮次上下文与运行结构化明细。

Revision ID: 0007_assistant_context
Revises: 0006_journey_eta_reconcile
Create Date: 2026-12-20
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0007_assistant_context"
down_revision: str | None = "0006_journey_eta_reconcile"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        "ALTER TABLE ai.conversation ADD COLUMN context jsonb NOT NULL DEFAULT '{}'::jsonb"
    )
    op.execute(
        """
        ALTER TABLE ai.conversation
        ADD COLUMN state text NOT NULL DEFAULT 'active'
        CHECK (state IN ('active','closed'))
        """
    )
    op.execute("ALTER TABLE ai.turn ADD COLUMN context jsonb NOT NULL DEFAULT '{}'::jsonb")
    op.execute("ALTER TABLE ai.run ADD COLUMN details jsonb NOT NULL DEFAULT '{}'::jsonb")


def downgrade() -> None:
    op.execute("ALTER TABLE ai.run DROP COLUMN IF EXISTS details")
    op.execute("ALTER TABLE ai.turn DROP COLUMN IF EXISTS context")
    op.execute("ALTER TABLE ai.conversation DROP COLUMN IF EXISTS state")
    op.execute("ALTER TABLE ai.conversation DROP COLUMN IF EXISTS context")
