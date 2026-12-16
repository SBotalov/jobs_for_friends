from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

from app.core.config import settings


def make_pool(max_size: int = 10) -> AsyncConnectionPool:
    """Open it with `async with make_pool() as pool`. Rows come back as dicts."""
    return AsyncConnectionPool(settings().dsn, min_size=1, max_size=max_size, open=False, kwargs={"row_factory": dict_row})
