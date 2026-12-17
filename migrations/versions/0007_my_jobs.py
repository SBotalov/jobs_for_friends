"""Jobs that people save, mark as applied or hide."""

from alembic import op

revision = "0007"
down_revision = "0006"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE user_job (
          user_id        bigint NOT NULL REFERENCES app_user(id) ON DELETE CASCADE,
          job_id         bigint NOT NULL,             -- no foreign key: closed jobs are deleted after 30 days, the mark stays
          state          text NOT NULL CHECK (state IN ('saved', 'applied', 'hidden')),
          marked_at      timestamptz NOT NULL DEFAULT now(),
          company_id     bigint NOT NULL,             -- with cluster_key: the card, also after it was closed and opened again
          cluster_key    bytea NOT NULL,
          title          text NOT NULL,               -- as it was when it was marked, for when the job is gone
          company_name   text NOT NULL,
          location       text NOT NULL,
          url            text NOT NULL,
          PRIMARY KEY (user_id, job_id)
        );
    """)


def downgrade() -> None:
    op.execute("DROP TABLE user_job")
