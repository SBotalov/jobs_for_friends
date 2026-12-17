"""When a job was last updated or came back, for the Newest order. `aggctl replay` fills in the updates so far."""

from alembic import op

revision = "0009"
down_revision = "0008"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        ALTER TABLE job_posting ADD COLUMN refreshed_at timestamptz;  -- by itself, or when it came back

        -- Every card gets the new fields fresh_at and updated_at. The worker sends them to the search index in the background.
        INSERT INTO search_outbox (index_name, entity_id, op) SELECT 'jobs', id, 'upsert' FROM dedup_cluster;
    """)


def downgrade() -> None:
    op.execute("ALTER TABLE job_posting DROP COLUMN refreshed_at")
