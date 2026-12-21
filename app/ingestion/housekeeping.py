"""Periodic upkeep: partitions, unverified boards, retention."""

import logging
from datetime import UTC, date, datetime, timedelta

from psycopg import AsyncConnection
from psycopg_pool import AsyncConnectionPool

from app.accounts import delete_expired_sessions
from app.ingestion.crawl import DEAD_PAGES, EMPTY
from app.ingestion.reconcile import set_hidden

log = logging.getLogger(__name__)

PARTITIONED = ("crawl_run", "job_event")
UNVERIFIED_AFTER = timedelta(hours=22)  # keeps closed jobs off the site within 24h even if a source is down (02 §3.2)
KEEP_EXPIRED = timedelta(days=30)


async def ensure_partitions(conn: AsyncConnection, today: date | None = None) -> None:
    """This month's and next month's. Runs at every start, so there is always one to write to."""
    first = (today or datetime.now(UTC).date()).replace(day=1)
    for _ in range(2):
        after = (first + timedelta(days=32)).replace(day=1)
        for table in PARTITIONED:
            await conn.execute(
                f"CREATE TABLE IF NOT EXISTS {table}_{first:%Y_%m} PARTITION OF {table} FOR VALUES FROM ('{first}') TO ('{after}')"
            )
        first = after


async def hide_unverified(conn: AsyncConnection) -> int:
    rows = await (await conn.execute(
        """SELECT DISTINCT t.id FROM crawl_target t JOIN job_posting j ON j.target_id = t.id AND j.status = 'active'
           WHERE t.last_success_at < now() - %s""", (UNVERIFIED_AFTER,)
    )).fetchall()  # fmt: skip
    return await set_hidden(conn, [r["id"] for r in rows], True) if rows else 0


async def wake_resting_boards(conn: AsyncConnection) -> int:
    """Boards whose week of rest is up go back in the queue: empty ones, and new ones whose job pages didn't open. A check
    that finds the same puts them back to rest."""
    cur = await conn.execute(
        """UPDATE crawl_target SET status = 'active', next_crawl_at = now()
           WHERE status = 'paused' AND status_reason = ANY(%s) AND next_crawl_at <= now()""",
        ([EMPTY, DEAD_PAGES],),
    )
    return cur.rowcount


async def delete_old(conn: AsyncConnection) -> int:
    cur = await conn.execute(
        "DELETE FROM job_posting WHERE status IN ('expired', 'removed') AND expired_at < now() - %s", (KEEP_EXPIRED,)
    )
    return cur.rowcount


async def close_crashed_runs(conn: AsyncConnection) -> None:
    """Runs that never finished because the process was stopped. Their boards are picked up again when the lease ends."""
    await conn.execute(
        """UPDATE crawl_run SET finished_at = now(), outcome = 'network_error', error_code = 'interrupted'
           WHERE outcome IS NULL AND started_at < now() - interval '1 hour'"""
    )


async def run(pool: AsyncConnectionPool) -> None:
    async with pool.connection() as conn:
        await ensure_partitions(conn)
        await close_crashed_runs(conn)
    async with pool.connection() as conn:
        hidden = await hide_unverified(conn)
    async with pool.connection() as conn:
        deleted = await delete_old(conn)
        await delete_expired_sessions(conn)
    async with pool.connection() as conn:
        woken = await wake_resting_boards(conn)
    if hidden or deleted or woken:
        log.info("housekeeping: hidden=%d deleted=%d resting boards due=%d", hidden, deleted, woken)
