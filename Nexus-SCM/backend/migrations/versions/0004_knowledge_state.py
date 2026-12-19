"""知识条目审核状态、审核人与撤回信息。

Revision ID: 0004_knowledge_state
Revises: 0003_connector_state
Create Date: 2026-12-20
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0004_knowledge_state"
down_revision: str | None = "0003_connector_state"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        """
        ALTER TABLE ai.doc
        ADD COLUMN state text NOT NULL DEFAULT 'active'
        CHECK (state IN ('pending','active','rejected','revoked','superseded'))
        """
    )
    op.execute("ALTER TABLE ai.doc ADD COLUMN review_reason text")
    op.execute("ALTER TABLE ai.doc ADD COLUMN created_by uuid")
    op.execute("ALTER TABLE ai.doc ADD COLUMN reviewed_at timestamptz")
    op.execute("ALTER TABLE ai.doc ADD COLUMN revoked_at timestamptz")
    op.execute("ALTER TABLE ai.doc ADD COLUMN revoke_reason text")
    op.execute(
        """
        ALTER TABLE ai.doc
        ADD CONSTRAINT ai_doc_created_by_fkey
        FOREIGN KEY (tenant_id, created_by) REFERENCES gov.person (tenant_id, id)
        """
    )
    op.execute("CREATE INDEX ai_doc_org_state ON ai.doc (tenant_id, org_id, state)")


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS ai.ai_doc_org_state")
    op.execute("ALTER TABLE ai.doc DROP CONSTRAINT IF EXISTS ai_doc_created_by_fkey")
    op.execute("ALTER TABLE ai.doc DROP COLUMN IF EXISTS revoke_reason")
    op.execute("ALTER TABLE ai.doc DROP COLUMN IF EXISTS revoked_at")
    op.execute("ALTER TABLE ai.doc DROP COLUMN IF EXISTS reviewed_at")
    op.execute("ALTER TABLE ai.doc DROP COLUMN IF EXISTS created_by")
    op.execute("ALTER TABLE ai.doc DROP COLUMN IF EXISTS review_reason")
    op.execute("ALTER TABLE ai.doc DROP COLUMN IF EXISTS state")
