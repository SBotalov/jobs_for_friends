"""One download can hold the jobs of many employers (Workable). Each employer is a target of its own, fed by the download."""

from alembic import op

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        ALTER TABLE crawl_target ADD COLUMN feed_id bigint REFERENCES crawl_target(id);  -- NULL: fetched by itself
        CREATE INDEX crawl_target_feed_idx ON crawl_target (feed_id) WHERE feed_id IS NOT NULL;
    """)


def downgrade() -> None:
    op.execute("ALTER TABLE crawl_target DROP COLUMN feed_id")
