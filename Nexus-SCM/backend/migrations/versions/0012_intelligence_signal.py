"""外部情报：风险信号匹配状态、证据地址、候选主体与核实/排除留痕。"""
from alembic import op

revision = "0012_intelligence_signal"
down_revision = "0011_quality_processing"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        ALTER TABLE risk.signal
          ADD COLUMN org_id uuid,
          ADD COLUMN state text NOT NULL DEFAULT 'pending',
          ADD COLUMN evidence_id uuid,
          ADD COLUMN evidence_url text,
          ADD COLUMN confidence numeric(12,9),
          ADD COLUMN candidate_ids jsonb NOT NULL DEFAULT '[]'::jsonb,
          ADD COLUMN subject_id uuid,
          ADD COLUMN matched_type text,
          ADD COLUMN matched_name text,
          ADD COLUMN confirmed_by uuid,
          ADD COLUMN confirmed_at timestamptz,
          ADD COLUMN dismissed_by uuid,
          ADD COLUMN dismissed_at timestamptz,
          ADD COLUMN dismiss_reason text,
          ADD COLUMN verification_task_id uuid
        """
    )
    op.execute(
        """
        ALTER TABLE risk.signal
          ADD CONSTRAINT signal_state_check CHECK (state IN ('pending','confirmed','dismissed'))
        """
    )
    op.execute("CREATE INDEX IF NOT EXISTS signal_org_state_idx ON risk.signal (tenant_id, org_id, state, observed_at)")


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS signal_org_state_idx")
    op.execute("ALTER TABLE risk.signal DROP CONSTRAINT IF EXISTS signal_state_check")
    op.execute(
        """
        ALTER TABLE risk.signal
          DROP COLUMN IF EXISTS verification_task_id,
          DROP COLUMN IF EXISTS dismiss_reason,
          DROP COLUMN IF EXISTS dismissed_at,
          DROP COLUMN IF EXISTS dismissed_by,
          DROP COLUMN IF EXISTS confirmed_at,
          DROP COLUMN IF EXISTS confirmed_by,
          DROP COLUMN IF EXISTS matched_name,
          DROP COLUMN IF EXISTS matched_type,
          DROP COLUMN IF EXISTS subject_id,
          DROP COLUMN IF EXISTS candidate_ids,
          DROP COLUMN IF EXISTS confidence,
          DROP COLUMN IF EXISTS evidence_url,
          DROP COLUMN IF EXISTS evidence_id,
          DROP COLUMN IF EXISTS state,
          DROP COLUMN IF EXISTS org_id
        """
    )
