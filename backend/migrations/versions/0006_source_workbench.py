"""Persist source imports and confirmed bulk-operation scopes."""
from alembic import op

revision = "0006_source_workbench"
down_revision = "0005_batch_projects"


def upgrade():
    op.execute("""CREATE TABLE source_imports (
        id TEXT PRIMARY KEY, filename TEXT NOT NULL, format TEXT NOT NULL,
        content BYTEA, job_id TEXT NOT NULL REFERENCES jobs(id),
        completed BOOLEAN NOT NULL DEFAULT false,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now()
    )""")
    op.execute("CREATE INDEX source_imports_created ON source_imports(created_at DESC,id)")
    op.execute("""CREATE TABLE source_import_rows (
        import_id TEXT NOT NULL REFERENCES source_imports(id) ON DELETE CASCADE,
        ordinal INTEGER NOT NULL, location TEXT NOT NULL, raw TEXT NOT NULL,
        values_json JSONB NOT NULL, status TEXT NOT NULL, reason TEXT NOT NULL DEFAULT '',
        source_id TEXT REFERENCES sources(id), PRIMARY KEY(import_id,ordinal)
    )""")
    op.execute("CREATE INDEX source_import_rows_status ON source_import_rows(import_id,status,ordinal)")
    op.execute("""CREATE TABLE source_bulk_previews (
        id TEXT PRIMARY KEY, request_json JSONB NOT NULL, items_json JSONB NOT NULL,
        result_json JSONB, expires_at TIMESTAMPTZ NOT NULL DEFAULT now() + interval '15 minutes'
    )""")
    op.execute("CREATE INDEX source_bulk_previews_expiry ON source_bulk_previews(expires_at)")


def downgrade():
    op.drop_table("source_bulk_previews")
    op.drop_table("source_import_rows")
    op.drop_table("source_imports")
