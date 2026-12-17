"""The Admin tab reads the crawl log by time. It grows by about 30,000 lines a day, and few of them changed any jobs."""

from alembic import op

revision = "0010"
down_revision = "0009"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE INDEX crawl_run_started_idx ON crawl_run (started_at);
        CREATE INDEX crawl_run_changed_idx ON crawl_run (started_at) WHERE jobs_new > 0 OR jobs_expired > 0;
    """)


def downgrade() -> None:
    op.execute("DROP INDEX crawl_run_started_idx, crawl_run_changed_idx")
