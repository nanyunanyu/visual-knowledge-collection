"""Associate in-progress vision writes with their durable job."""
from alembic import op

revision = "0004_vision_ownership"
down_revision = "0003_import_receipt"


def upgrade():
    op.execute("ALTER TABLE record_vision ADD COLUMN active_job_id TEXT")
    op.execute("CREATE INDEX record_vision_active_job ON record_vision(active_job_id) WHERE active_job_id IS NOT NULL")


def downgrade():
    op.drop_column("record_vision", "active_job_id")
