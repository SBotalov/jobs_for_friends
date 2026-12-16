"""Anonymous visitor counts. No IP addresses: a visitor is a hash made with a random key that is deleted the next day."""

from alembic import op

revision = "0005"
down_revision = "0004"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE traffic_salt (                 -- today's key only; left out of the backups
          day      date PRIMARY KEY,
          salt     bytea NOT NULL
        );
        CREATE TABLE traffic_visitor (
          day      date NOT NULL,
          visitor  bytea NOT NULL,                  -- HMAC of address and browser type; can't be linked to another day
          pages    integer NOT NULL DEFAULT 0,
          PRIMARY KEY (day, visitor)
        );
        CREATE TABLE traffic_count (
          day      date NOT NULL,
          kind     text NOT NULL CHECK (kind IN ('page', 'search', 'place', 'click')),
          what     text NOT NULL CHECK (length(what) BETWEEN 1 AND 100),   -- a page, words, a place, or a company's slug
          n        integer NOT NULL DEFAULT 0,
          PRIMARY KEY (day, kind, what)
        );
    """)


def downgrade() -> None:
    op.execute("DROP TABLE traffic_salt, traffic_visitor, traffic_count")
