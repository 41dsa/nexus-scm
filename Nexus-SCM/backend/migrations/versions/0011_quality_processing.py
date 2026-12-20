"""数据质量：问题行状态、规则、原值/修正值、证据与复验处理字段。"""
from alembic import op

revision = "0011_quality_processing"
down_revision = "0010_delay_milestone_correction"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        ALTER TABLE gov.problem
          ADD COLUMN org_id uuid,
          ADD COLUMN state text NOT NULL DEFAULT 'open',
          ADD COLUMN rule_code text NOT NULL DEFAULT 'legacy',
          ADD COLUMN severity text NOT NULL DEFAULT 'warning',
          ADD COLUMN original_value text,
          ADD COLUMN fixed_value text,
          ADD COLUMN evidence_id uuid,
          ADD COLUMN fixed_by uuid,
          ADD COLUMN fixed_at timestamptz,
          ADD COLUMN verified_by uuid,
          ADD COLUMN verified_at timestamptz,
          ADD COLUMN replay_ref text
        """
    )
    op.execute(
        """
        UPDATE gov.problem p
        SET org_id = c.org_id
        FROM gov.batch b
        JOIN gov.connector c ON c.tenant_id = b.tenant_id AND c.id = b.connector_id
        WHERE p.batch_id = b.id AND p.tenant_id = b.tenant_id AND p.org_id IS NULL
        """
    )
    op.execute("UPDATE gov.problem SET org_id = (SELECT id FROM gov.org LIMIT 1) WHERE org_id IS NULL")
    op.execute("ALTER TABLE gov.problem ALTER COLUMN org_id SET NOT NULL")
    op.execute(
        """
        ALTER TABLE gov.problem
          ADD CONSTRAINT problem_state_check CHECK (state IN ('open','fixed','verified'))
        """
    )
    op.execute("CREATE INDEX IF NOT EXISTS problem_org_batch_state_idx ON gov.problem (tenant_id, org_id, batch_id, state)")


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS problem_org_batch_state_idx")
    op.execute("ALTER TABLE gov.problem DROP CONSTRAINT IF EXISTS problem_state_check")
    op.execute(
        """
        ALTER TABLE gov.problem
          DROP COLUMN IF EXISTS replay_ref,
          DROP COLUMN IF EXISTS verified_at,
          DROP COLUMN IF EXISTS verified_by,
          DROP COLUMN IF EXISTS fixed_at,
          DROP COLUMN IF EXISTS fixed_by,
          DROP COLUMN IF EXISTS evidence_id,
          DROP COLUMN IF EXISTS fixed_value,
          DROP COLUMN IF EXISTS original_value,
          DROP COLUMN IF EXISTS severity,
          DROP COLUMN IF EXISTS rule_code,
          DROP COLUMN IF EXISTS state,
          DROP COLUMN IF EXISTS org_id
        """
    )
