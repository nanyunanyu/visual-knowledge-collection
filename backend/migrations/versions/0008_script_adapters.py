"""Add standalone script adapter columns to gallery_adapters."""
from alembic import op

revision = "0008_script_adapters"
down_revision = "0007_discovery_ledger"


def upgrade():
    op.execute("ALTER TABLE gallery_adapters ADD COLUMN kind TEXT NOT NULL DEFAULT 'declarative'")
    op.execute("ALTER TABLE gallery_adapters ADD COLUMN script_code TEXT NOT NULL DEFAULT ''")
    op.execute("ALTER TABLE gallery_adapters ADD COLUMN script_sha256 TEXT NOT NULL DEFAULT ''")
    op.execute("ALTER TABLE gallery_adapters ADD COLUMN strategy_summary TEXT NOT NULL DEFAULT ''")
    op.execute("ALTER TABLE gallery_adapters ADD COLUMN enabled INTEGER NOT NULL DEFAULT 1")
    op.execute("ALTER TABLE gallery_adapters ADD COLUMN disabled_reason TEXT NOT NULL DEFAULT ''")


def downgrade():
    op.execute("ALTER TABLE gallery_adapters DROP COLUMN disabled_reason")
    op.execute("ALTER TABLE gallery_adapters DROP COLUMN enabled")
    op.execute("ALTER TABLE gallery_adapters DROP COLUMN strategy_summary")
    op.execute("ALTER TABLE gallery_adapters DROP COLUMN script_sha256")
    op.execute("ALTER TABLE gallery_adapters DROP COLUMN script_code")
    op.execute("ALTER TABLE gallery_adapters DROP COLUMN kind")
