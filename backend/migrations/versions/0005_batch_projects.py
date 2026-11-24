"""Group batches into projects and retain an explicit ungrouped bucket."""
from alembic import op

revision = "0005_batch_projects"
down_revision = "0004_vision_ownership"


def upgrade():
    op.execute("""CREATE TABLE projects (
        id TEXT PRIMARY KEY,
        name TEXT NOT NULL,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )""")
    op.execute("CREATE UNIQUE INDEX projects_name_unique ON projects(lower(name))")
    op.execute("INSERT INTO projects(id,name,created_at,updated_at) VALUES('ungrouped','未分组',now()::text,now()::text)")
    op.execute("ALTER TABLE batches ADD COLUMN project_id TEXT REFERENCES projects(id)")
    op.execute("UPDATE batches SET project_id='ungrouped'")
    op.execute("ALTER TABLE batches ALTER COLUMN project_id SET DEFAULT 'ungrouped'")
    op.execute("ALTER TABLE batches ALTER COLUMN project_id SET NOT NULL")
    op.execute("CREATE INDEX batches_project_created ON batches(project_id,created_at DESC)")


def downgrade():
    op.execute("DROP INDEX batches_project_created")
    op.drop_column("batches", "project_id")
    op.execute("DROP TABLE projects")
