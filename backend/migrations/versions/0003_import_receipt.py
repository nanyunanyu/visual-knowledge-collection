"""Track the SQLite snapshot imported into PostgreSQL."""
from alembic import op

revision = "0003_import_receipt"
down_revision = "0002_jobs"


def upgrade():
    op.execute("""CREATE TABLE IF NOT EXISTS sqlite_import_receipt (
        singleton INTEGER PRIMARY KEY CHECK (singleton=1),
        fingerprint TEXT NOT NULL, counts JSONB NOT NULL,
        imported_at TIMESTAMPTZ NOT NULL DEFAULT now()
    )""")


def downgrade():
    op.drop_table("sqlite_import_receipt")
