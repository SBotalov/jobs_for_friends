"""Boards that were empty at their first check used to rest for good. Now they are checked once a week (EMPTY in
app/ingestion/crawl.py). The first of those checks comes a week after the board's first one, so they don't all come at once."""

from alembic import op

revision = "0011"
down_revision = "0010"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        UPDATE crawl_target SET status_reason = 'no jobs yet',
          next_crawl_at = greatest(now(), COALESCE(last_attempt_at, now()) + interval '7 days' * (0.9 + 0.1 * random()))
        WHERE status = 'paused' AND status_reason = 'no jobs on first check'
    """)


def downgrade() -> None:
    op.execute("""UPDATE crawl_target SET status = 'paused', status_reason = 'no jobs on first check'
                  WHERE status_reason = 'no jobs yet'""")
