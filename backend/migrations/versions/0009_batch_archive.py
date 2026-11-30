"""Add an archive timestamp so finished batches can leave the default list."""
from alembic import op

revision = "0009_batch_archive"
down_revision = "0008_script_adapters"


def upgrade():
    op.execute("ALTER TABLE batches ADD COLUMN archived_at TEXT NOT NULL DEFAULT ''")
    op.execute("CREATE INDEX batches_archived_created ON batches(archived_at, created_at DESC)")


def downgrade():
    op.execute("DROP INDEX batches_archived_created")
    op.drop_column("batches", "archived_at")
