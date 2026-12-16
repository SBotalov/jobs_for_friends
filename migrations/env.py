from alembic import context
from sqlalchemy import create_engine, pool

from app.core.config import settings

url = settings().dsn.replace("postgresql://", "postgresql+psycopg://", 1)

with create_engine(url, poolclass=pool.NullPool).connect() as connection:
    context.configure(connection=connection, target_metadata=None)
    with context.begin_transaction():
        context.run_migrations()
