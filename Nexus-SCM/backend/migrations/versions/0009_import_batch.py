"""数据接入：导入批次模板、文件、映射、逐行差异、预览摘要与提交留痕。

Revision ID: 0009_import_batch
Revises: 0008_run_log
Create Date: 2026-12-20
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0009_import_batch"
down_revision: str | None = "0008_run_log"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    for statement in (
        "ALTER TABLE gov.batch ADD COLUMN template text",
        "ALTER TABLE gov.batch ADD COLUMN file_id uuid",
        "ALTER TABLE gov.batch ADD COLUMN snapshot_id uuid",
        "ALTER TABLE gov.batch ADD COLUMN preview_digest text",
        """
        ALTER TABLE gov.batch
        ADD COLUMN import_state text NOT NULL DEFAULT 'pending_preview'
        CHECK (import_state IN ('pending_preview','validated','committed','reconciled','rejected'))
        """,
        "ALTER TABLE gov.batch ADD COLUMN mappings jsonb NOT NULL DEFAULT '{}'::jsonb",
        "ALTER TABLE gov.batch ADD COLUMN diff jsonb NOT NULL DEFAULT '{}'::jsonb",
        "ALTER TABLE gov.batch ADD COLUMN row_count integer NOT NULL DEFAULT 0",
        "ALTER TABLE gov.batch ADD COLUMN previewed_at timestamptz",
        "ALTER TABLE gov.batch ADD COLUMN previewed_by uuid",
        "ALTER TABLE gov.batch ADD COLUMN committed_at timestamptz",
        "ALTER TABLE gov.batch ADD COLUMN committed_by uuid",
        """
        ALTER TABLE gov.batch ADD CONSTRAINT gov_batch_file_fkey
        FOREIGN KEY (tenant_id, file_id) REFERENCES gov.file_ref (tenant_id, id)
        """,
        """
        ALTER TABLE gov.batch ADD CONSTRAINT gov_batch_snapshot_fkey
        FOREIGN KEY (tenant_id, snapshot_id) REFERENCES gov.snapshot (tenant_id, id)
        """,
        """
        ALTER TABLE gov.batch ADD CONSTRAINT gov_batch_previewed_by_fkey
        FOREIGN KEY (tenant_id, previewed_by) REFERENCES gov.person (tenant_id, id)
        """,
        """
        ALTER TABLE gov.batch ADD CONSTRAINT gov_batch_committed_by_fkey
        FOREIGN KEY (tenant_id, committed_by) REFERENCES gov.person (tenant_id, id)
        """,
        "CREATE INDEX gov_batch_connector_checksum ON gov.batch (tenant_id, connector_id, checksum)",
        "CREATE INDEX gov_batch_import_state ON gov.batch (tenant_id, import_state)",
    ):
        op.execute(statement)


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS gov.gov_batch_import_state")
    op.execute("DROP INDEX IF EXISTS gov.gov_batch_connector_checksum")
    op.execute("ALTER TABLE gov.batch DROP CONSTRAINT IF EXISTS gov_batch_committed_by_fkey")
    op.execute("ALTER TABLE gov.batch DROP CONSTRAINT IF EXISTS gov_batch_previewed_by_fkey")
    op.execute("ALTER TABLE gov.batch DROP CONSTRAINT IF EXISTS gov_batch_snapshot_fkey")
    op.execute("ALTER TABLE gov.batch DROP CONSTRAINT IF EXISTS gov_batch_file_fkey")
    for column in (
        "committed_by",
        "committed_at",
        "previewed_by",
        "previewed_at",
        "row_count",
        "diff",
        "mappings",
        "import_state",
        "preview_digest",
        "snapshot_id",
        "file_id",
        "template",
    ):
        op.execute(f"ALTER TABLE gov.batch DROP COLUMN IF EXISTS {column}")
