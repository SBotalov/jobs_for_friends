"""Saved searches and their daily alerts through the Telegram bot."""

from alembic import op

revision = "0008"
down_revision = "0007"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE saved_search (
          id             bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
          user_id        bigint NOT NULL REFERENCES app_user(id) ON DELETE CASCADE,
          query          text NOT NULL,               -- the address after /jobs?, in its fixed order and without the page
          name           text,                        -- empty: the page describes the search
          created_at     timestamptz NOT NULL DEFAULT now(),
          seen_at        timestamptz NOT NULL DEFAULT now(),  -- jobs that appeared later are new
          alert_at       timestamptz,                 -- when the next alert is due; empty: no alerts
          alerted_until  timestamptz,                 -- jobs that appeared up to here were already reported
          UNIQUE (user_id, query),
          CHECK (alert_at IS NULL OR alerted_until IS NOT NULL)
        );
        CREATE INDEX saved_search_due_idx ON saved_search (alert_at) WHERE alert_at IS NOT NULL;

        ALTER TABLE app_user ADD COLUMN unreachable_at timestamptz;  -- the bot may not write to them (since then)

        -- Every card gets the new field new_at. The worker sends them to the search index in the background.
        INSERT INTO search_outbox (index_name, entity_id, op) SELECT 'jobs', id, 'upsert' FROM dedup_cluster;
    """)


def downgrade() -> None:
    op.execute("ALTER TABLE app_user DROP COLUMN unreachable_at")
    op.execute("DROP TABLE saved_search")
