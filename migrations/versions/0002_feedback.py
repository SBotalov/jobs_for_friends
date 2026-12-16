"""Feedback from visitors, kept here until it has reached Slack."""

from alembic import op

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE feedback (
          id               bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
          message          text NOT NULL CHECK (length(message) BETWEEN 1 AND 2000),
          page             text,                              -- where the visitor was, e.g. '/jobs?zone=emea'
          created_at       timestamptz NOT NULL DEFAULT now(),
          sent_at          timestamptz,                       -- NULL until Slack has accepted it
          attempts         integer NOT NULL DEFAULT 0,
          next_attempt_at  timestamptz NOT NULL DEFAULT now(),
          last_error       text
        );
        CREATE INDEX feedback_unsent_idx ON feedback (next_attempt_at) WHERE sent_at IS NULL;
    """)


def downgrade() -> None:
    op.execute("DROP TABLE feedback")
