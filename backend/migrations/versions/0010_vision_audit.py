"""Add model audit columns to record_vision and review_vision_job."""
from alembic import op

revision = "0010_vision_audit"
down_revision = "0009_batch_archive"


def upgrade():
    op.execute("ALTER TABLE record_vision ADD COLUMN audit_status TEXT NOT NULL DEFAULT 'pending'")
    op.execute("ALTER TABLE record_vision ADD COLUMN audit_target TEXT NOT NULL DEFAULT 'record'")
    op.execute("ALTER TABLE record_vision ADD COLUMN audit_summary TEXT NOT NULL DEFAULT ''")
    op.execute("ALTER TABLE record_vision ADD COLUMN audit_issues_json TEXT NOT NULL DEFAULT '[]'")
    op.execute("ALTER TABLE record_vision ADD COLUMN audit_fix_instruction TEXT NOT NULL DEFAULT ''")
    op.execute("ALTER TABLE record_vision ADD COLUMN audit_model TEXT NOT NULL DEFAULT ''")
    op.execute("ALTER TABLE record_vision ADD COLUMN audit_attempts INTEGER NOT NULL DEFAULT 0")
    op.execute("ALTER TABLE record_vision ADD COLUMN audited_at TEXT NOT NULL DEFAULT ''")
    op.execute("ALTER TABLE record_vision ADD COLUMN audited_content_hash TEXT NOT NULL DEFAULT ''")
    op.execute("ALTER TABLE record_vision ADD COLUMN image_issue TEXT NOT NULL DEFAULT ''")
    op.execute("ALTER TABLE review_vision_job ADD COLUMN kind TEXT NOT NULL DEFAULT 'generate'")
    op.execute("ALTER TABLE review_vision_job ADD COLUMN audit_passed INTEGER NOT NULL DEFAULT 0")
    op.execute("ALTER TABLE review_vision_job ADD COLUMN audit_blocked INTEGER NOT NULL DEFAULT 0")


def downgrade():
    op.execute("ALTER TABLE review_vision_job DROP COLUMN audit_blocked")
    op.execute("ALTER TABLE review_vision_job DROP COLUMN audit_passed")
    op.execute("ALTER TABLE review_vision_job DROP COLUMN kind")
    op.execute("ALTER TABLE record_vision DROP COLUMN image_issue")
    op.execute("ALTER TABLE record_vision DROP COLUMN audited_content_hash")
    op.execute("ALTER TABLE record_vision DROP COLUMN audited_at")
    op.execute("ALTER TABLE record_vision DROP COLUMN audit_attempts")
    op.execute("ALTER TABLE record_vision DROP COLUMN audit_model")
    op.execute("ALTER TABLE record_vision DROP COLUMN audit_fix_instruction")
    op.execute("ALTER TABLE record_vision DROP COLUMN audit_issues_json")
    op.execute("ALTER TABLE record_vision DROP COLUMN audit_summary")
    op.execute("ALTER TABLE record_vision DROP COLUMN audit_target")
    op.execute("ALTER TABLE record_vision DROP COLUMN audit_status")
