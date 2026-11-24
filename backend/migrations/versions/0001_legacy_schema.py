"""Baseline PostgreSQL schema for the workbench."""
from pathlib import Path

from alembic import op

revision = "0001_legacy_schema"
down_revision = None


def upgrade():
    for statement in Path(__file__).with_suffix(".sql").read_text().split(";"):
        if statement.strip():
            op.execute(statement)


def downgrade():
    raise RuntimeError("Restore the pre-migration backup to roll back the workbench baseline")
