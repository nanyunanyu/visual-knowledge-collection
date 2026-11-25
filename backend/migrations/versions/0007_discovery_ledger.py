"""Remember whether a discovery batch may take sources from the ledger."""
from alembic import op

revision = "0007_discovery_ledger"
down_revision = "0006_source_workbench"


def upgrade():
    op.execute("ALTER TABLE gallery_jobs ADD COLUMN prefer_ledger INTEGER NOT NULL DEFAULT 0")


def downgrade():
    op.execute("ALTER TABLE gallery_jobs DROP COLUMN prefer_ledger")
