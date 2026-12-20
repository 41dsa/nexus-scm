"""库存调拨：记录已检验放行数量，与在途、签收、报损、取消共同参与调拨守恒。"""
from alembic import op

revision = "0013_transfer_released"
down_revision = "0012_intelligence_signal"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        ALTER TABLE logi.move
          ADD COLUMN released numeric(22,6) NOT NULL DEFAULT 0
        """
    )
    op.execute(
        """
        ALTER TABLE logi.move
          ADD CONSTRAINT move_released_check CHECK (released >= 0 AND released <> 'NaN')
        """
    )
    op.execute(
        """
        ALTER TABLE logi.move
          ADD CONSTRAINT move_released_balance CHECK (released <= received)
        """
    )


def downgrade() -> None:
    op.execute("ALTER TABLE logi.move DROP CONSTRAINT IF EXISTS move_released_balance")
    op.execute("ALTER TABLE logi.move DROP CONSTRAINT IF EXISTS move_released_check")
    op.execute("ALTER TABLE logi.move DROP COLUMN IF EXISTS released")
