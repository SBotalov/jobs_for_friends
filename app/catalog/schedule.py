from psycopg import AsyncConnection

# How often boards are checked. The database is the only place this is kept; `aggctl schedule` changes it.
CURRENT_INTERVAL = "COALESCE((SELECT mode() WITHIN GROUP (ORDER BY min_interval) FROM crawl_target), interval '6 hours')"


async def set_interval(conn: AsyncConnection, hours: int) -> int:
    """Every board gets the new interval and its next check is moved to match, spread out a little."""
    cur = await conn.execute(
        """UPDATE crawl_target SET min_interval = make_interval(hours => %(h)s),
             next_crawl_at = CASE WHEN status = 'active' AND lease_owner IS NULL AND last_attempt_at IS NOT NULL
               THEN last_attempt_at + make_interval(hours => %(h)s) * (0.9 + 0.1 * random()) ELSE next_crawl_at END""",
        {"h": hours},
    )
    return cur.rowcount
