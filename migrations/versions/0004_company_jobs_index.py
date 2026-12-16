"""Counting a company's open jobs read the whole table: the old index only covers one posting per group, and nothing uses it."""

from alembic import op

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE INDEX IF NOT EXISTS job_company_idx ON job_posting (company_id) WHERE status = 'active';
        DROP INDEX IF EXISTS job_company_active_idx;
    """)


def downgrade() -> None:
    op.execute("""
        CREATE INDEX job_company_active_idx ON job_posting (company_id, listed_at DESC, id DESC)
          WHERE status = 'active' AND is_canonical;
        DROP INDEX job_company_idx;
    """)
