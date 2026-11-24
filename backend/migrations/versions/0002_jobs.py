"""Durable workbench jobs and transactionally staged broker deliveries."""
from pathlib import Path

from alembic import op

revision = "0002_jobs"
down_revision = "0001_legacy_schema"


def upgrade():
    for statement in Path(__file__).with_suffix(".sql").read_text().split(";"):
        if statement.strip():
            op.execute(statement)


def downgrade():
    op.drop_table("job_outbox")
    op.drop_table("jobs")
