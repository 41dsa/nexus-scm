"""运输详情：运段 ETA 修订历史、预测冻结与到货对账状态。

Revision ID: 0006_journey_eta_reconcile
Revises: 0005_forecast_quality
Create Date: 2026-12-20
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0006_journey_eta_reconcile"
down_revision: str | None = "0005_forecast_quality"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        "ALTER TABLE logi.leg ADD COLUMN eta_history jsonb NOT NULL DEFAULT '[]'::jsonb"
    )
    op.execute(
        """
        ALTER TABLE logi.leg
        ADD COLUMN reconcile_state text NOT NULL DEFAULT 'not_due'
        CHECK (reconcile_state IN ('not_due','pending','completed'))
        """
    )
    op.execute("ALTER TABLE logi.leg ADD COLUMN reconcile_requested_at timestamptz")


def downgrade() -> None:
    op.execute("ALTER TABLE logi.leg DROP COLUMN IF EXISTS reconcile_requested_at")
    op.execute("ALTER TABLE logi.leg DROP COLUMN IF EXISTS reconcile_state")
    op.execute("ALTER TABLE logi.leg DROP COLUMN IF EXISTS eta_history")
