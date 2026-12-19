"""需求预测质量字段：异常标记、人工修订人/时间与回测误差持久化。

Revision ID: 0005_forecast_quality
Revises: 0004_knowledge_state
Create Date: 2026-12-20
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0005_forecast_quality"
down_revision: str | None = "0004_knowledge_state"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        "ALTER TABLE plan.forecast ADD COLUMN abnormal boolean NOT NULL DEFAULT false"
    )
    op.execute("ALTER TABLE plan.forecast ADD COLUMN adjusted_by uuid")
    op.execute("ALTER TABLE plan.forecast ADD COLUMN adjusted_at timestamptz")
    op.execute(
        """
        ALTER TABLE plan.forecast
        ADD COLUMN error_rate numeric(22,6)
        CHECK (error_rate IS NULL OR error_rate >= 0)
        """
    )
    op.execute("ALTER TABLE plan.forecast ADD COLUMN error_note text")
    op.execute("ALTER TABLE plan.forecast ADD COLUMN backtest_model text")
    op.execute("ALTER TABLE plan.forecast ADD COLUMN backtest_cutoff date")
    op.execute(
        """
        ALTER TABLE plan.forecast
        ADD COLUMN backtest_wape numeric(22,6)
        CHECK (backtest_wape IS NULL OR backtest_wape >= 0)
        """
    )
    op.execute(
        """
        ALTER TABLE plan.forecast
        ADD COLUMN backtest_abs_error numeric(22,6)
        CHECK (backtest_abs_error IS NULL OR backtest_abs_error >= 0)
        """
    )
    op.execute(
        """
        ALTER TABLE plan.forecast
        ADD COLUMN backtest_actual_total numeric(22,6)
        CHECK (backtest_actual_total IS NULL OR backtest_actual_total >= 0)
        """
    )
    op.execute("ALTER TABLE plan.forecast ADD COLUMN backtest_samples integer")
    op.execute("ALTER TABLE plan.forecast ADD COLUMN backtest_note text")
    op.execute("ALTER TABLE plan.forecast ADD COLUMN backtested_at timestamptz")
    op.execute(
        """
        ALTER TABLE plan.forecast
        ADD CONSTRAINT forecast_adjusted_by_fkey
        FOREIGN KEY (tenant_id, adjusted_by) REFERENCES gov.person (tenant_id, id)
        """
    )
    op.execute(
        "CREATE INDEX forecast_backtest_idx ON plan.forecast "
        "(tenant_id, snapshot_id, backtest_model, backtest_cutoff)"
    )


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS plan.forecast_backtest_idx")
    op.execute("ALTER TABLE plan.forecast DROP CONSTRAINT IF EXISTS forecast_adjusted_by_fkey")
    for column in (
        "backtested_at",
        "backtest_note",
        "backtest_samples",
        "backtest_actual_total",
        "backtest_abs_error",
        "backtest_wape",
        "backtest_cutoff",
        "backtest_model",
        "error_note",
        "error_rate",
        "adjusted_at",
        "adjusted_by",
        "abnormal",
    ):
        op.execute(f"ALTER TABLE plan.forecast DROP COLUMN IF EXISTS {column}")
