"""AI 运行日志：关联号、组织、耗时、脱敏工具参数、写标记与重放/人工修订字段。

Revision ID: 0008_run_log
Revises: 0007_assistant_context
Create Date: 2026-12-20
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0008_run_log"
down_revision: str | None = "0007_assistant_context"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    for statement in (
        "ALTER TABLE ai.run ADD COLUMN org_id uuid",
        "ALTER TABLE ai.run ADD COLUMN trace text",
        "ALTER TABLE ai.run ADD COLUMN started_at timestamptz",
        "ALTER TABLE ai.run ADD COLUMN finished_at timestamptz",
        "ALTER TABLE ai.run ADD COLUMN duration_ms bigint NOT NULL DEFAULT 0 CHECK (duration_ms>=0)",
        "ALTER TABLE ai.run ADD COLUMN replay_of uuid",
        "ALTER TABLE ai.run ADD COLUMN replay_step bigint",
        "ALTER TABLE ai.run ADD COLUMN manual_revision text",
        "ALTER TABLE ai.run ADD COLUMN revised_by uuid",
        "ALTER TABLE ai.run ADD COLUMN revised_at timestamptz",
        """
        ALTER TABLE ai.run ADD CONSTRAINT ai_run_org_fkey
        FOREIGN KEY (tenant_id, org_id) REFERENCES gov.org (tenant_id, id)
        """,
        """
        ALTER TABLE ai.run ADD CONSTRAINT ai_run_replay_of_fkey
        FOREIGN KEY (tenant_id, replay_of) REFERENCES ai.run (tenant_id, id)
        """,
        """
        ALTER TABLE ai.run ADD CONSTRAINT ai_run_revised_by_fkey
        FOREIGN KEY (tenant_id, revised_by) REFERENCES gov.person (tenant_id, id)
        """,
        "CREATE INDEX ai_run_org_created ON ai.run (tenant_id, org_id, created_at)",
        "ALTER TABLE ai.tool_call ADD COLUMN params jsonb NOT NULL DEFAULT '{}'::jsonb",
        "ALTER TABLE ai.tool_call ADD COLUMN duration_ms bigint NOT NULL DEFAULT 0 CHECK (duration_ms>=0)",
        "ALTER TABLE ai.tool_call ADD COLUMN is_write boolean NOT NULL DEFAULT false",
        "ALTER TABLE ai.tool_call ADD COLUMN error_text text",
        "ALTER TABLE ai.tool_call ADD COLUMN started_at timestamptz",
        "ALTER TABLE ai.tool_call ADD COLUMN finished_at timestamptz",
    ):
        op.execute(statement)


def downgrade() -> None:
    for column in (
        "finished_at",
        "started_at",
        "error_text",
        "is_write",
        "duration_ms",
        "params",
    ):
        op.execute(f"ALTER TABLE ai.tool_call DROP COLUMN IF EXISTS {column}")
    op.execute("DROP INDEX IF EXISTS ai.ai_run_org_created")
    op.execute("ALTER TABLE ai.run DROP CONSTRAINT IF EXISTS ai_run_revised_by_fkey")
    op.execute("ALTER TABLE ai.run DROP CONSTRAINT IF EXISTS ai_run_replay_of_fkey")
    op.execute("ALTER TABLE ai.run DROP CONSTRAINT IF EXISTS ai_run_org_fkey")
    for column in (
        "revised_at",
        "revised_by",
        "manual_revision",
        "replay_step",
        "replay_of",
        "duration_ms",
        "finished_at",
        "started_at",
        "trace",
        "org_id",
    ):
        op.execute(f"ALTER TABLE ai.run DROP COLUMN IF EXISTS {column}")
