"""Accounts for people who sign in with Telegram, and their sessions."""

from alembic import op

revision = "0006"
down_revision = "0005"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE app_user (
          id             bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
          telegram_id    bigint UNIQUE,               -- may be empty, so that another way to sign in can be added later
          name           text NOT NULL,
          username       text,
          created_at     timestamptz NOT NULL DEFAULT now(),
          last_login_at  timestamptz NOT NULL DEFAULT now()
        );
        CREATE TABLE user_session (
          token_hash     bytea PRIMARY KEY,           -- SHA-256 of the cookie, so a leaked backup signs nobody in
          user_id        bigint NOT NULL REFERENCES app_user(id) ON DELETE CASCADE,
          created_at     timestamptz NOT NULL DEFAULT now(),
          expires_at     timestamptz NOT NULL
        );
        CREATE INDEX user_session_user_idx ON user_session (user_id);
    """)


def downgrade() -> None:
    op.execute("DROP TABLE user_session, app_user")
