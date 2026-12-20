"""异常分析：运输里程碑更正保存旧值、运段实际到达重算旧值与证据留痕。"""
from alembic import op

revision = "0010_delay_milestone_correction"
down_revision = "0009_import_batch"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        ALTER TABLE logi.milestone
          ADD COLUMN corrected_at timestamptz,
          ADD COLUMN prev_location text,
          ADD COLUMN prev_occurred_at timestamptz,
          ADD COLUMN prev_received_at timestamptz,
          ADD COLUMN evidence_id uuid
        """
    )
    op.execute(
        """
        ALTER TABLE logi.leg
          ADD COLUMN delay_corrected_at timestamptz,
          ADD COLUMN prev_actual_at timestamptz
        """
    )


def downgrade() -> None:
    op.execute(
        """
        ALTER TABLE logi.leg
          DROP COLUMN IF EXISTS prev_actual_at,
          DROP COLUMN IF EXISTS delay_corrected_at
        """
    )
    op.execute(
        """
        ALTER TABLE logi.milestone
          DROP COLUMN IF EXISTS evidence_id,
          DROP COLUMN IF EXISTS prev_received_at,
          DROP COLUMN IF EXISTS prev_occurred_at,
          DROP COLUMN IF EXISTS prev_location,
          DROP COLUMN IF EXISTS corrected_at
        """
    )
