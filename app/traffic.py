"""Counts visits from the internet without knowing who they are. Nothing is stored on the visitor's device for this."""

import asyncio
import hmac
import logging
import secrets
from datetime import UTC, date, datetime

from psycopg_pool import AsyncConnectionPool

log = logging.getLogger("uvicorn.error")

PAGES = {
    "/jobs": "jobs",
    "/my-jobs": "my jobs",
    "/my-searches": "my searches",
    "/companies": "companies",
    "/sources": "sources",
    "/feedback": "feedback",
}
PARTS = {"/companies/": "one company", "/searches/": "new jobs of a search"}
TYPING = 8  # seconds without a new search before the last one counts; the search box searches while you type


def page_name(path: str) -> str | None:
    return PAGES.get(path) or next((name for start, name in PARTS.items() if path.startswith(start)), None)


class Traffic:
    def __init__(self, pool: AsyncConnectionPool, typing: float = TYPING):
        self._pool, self._typing = pool, typing
        self._today: date | None = None
        self._salt = b""
        self._latest: dict[bytes, tuple[str, str]] = {}
        self._counted: set[tuple] = set()
        self._tasks: set[asyncio.Task] = set()

    def visit(self, ip: str, browser: str, page: str | None, searched: tuple[str, str] | None) -> None:
        """Returns at once. `page` is None when only part of a page was updated."""
        self._start(self._visit(ip, browser, page, searched))

    def click(self, company: str) -> None:
        self._start(self._click(company))

    async def settle(self) -> None:
        while self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)

    def _start(self, work) -> None:
        task = asyncio.create_task(self._quietly(work))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _quietly(self, work) -> None:
        try:
            await work
        except Exception:  # counting must never get in the way of the site
            log.exception("a visit could not be counted")

    async def _visitor(self, conn, ip: str, browser: str) -> tuple[date, bytes]:
        today = datetime.now(UTC).date()
        if today != self._today:
            await conn.execute("DELETE FROM traffic_salt WHERE day < %s", (today,))
            await conn.execute(
                "INSERT INTO traffic_salt VALUES (%s, %s) ON CONFLICT DO NOTHING", (today, secrets.token_bytes(32))
            )
            row = await (await conn.execute("SELECT salt FROM traffic_salt WHERE day = %s", (today,))).fetchone()
            self._today, self._salt = today, bytes(row["salt"])
            self._latest.clear()
            self._counted.clear()
        return today, hmac.new(self._salt, f"{ip}\n{browser}".encode(), "sha256").digest()[:16]

    async def _visit(self, ip: str, browser: str, page: str | None, searched: tuple[str, str] | None) -> None:
        async with self._pool.connection() as conn:
            day, visitor = await self._visitor(conn, ip, browser)
            await conn.execute(
                """INSERT INTO traffic_visitor VALUES (%s, %s, %s) ON CONFLICT (day, visitor)
                   DO UPDATE SET pages = traffic_visitor.pages + EXCLUDED.pages""",
                (day, visitor, int(page is not None)),
            )
            if page:
                await self._add(conn, day, "page", page)
        if searched is None:
            return
        self._latest[visitor] = searched
        await asyncio.sleep(self._typing)
        if self._latest.get(visitor) is not searched:  # they typed on
            return
        async with self._pool.connection() as conn:
            for kind, what in zip(("search", "place"), searched, strict=True):
                what = " ".join(what.lower().split())[:100] if kind == "search" else what[:100]
                if what and (visitor, kind, what) not in self._counted:  # once per visitor and day
                    self._counted.add((visitor, kind, what))
                    await self._add(conn, day, kind, what)

    async def _click(self, company: str) -> None:
        async with self._pool.connection() as conn:
            if await (await conn.execute("SELECT 1 FROM company WHERE slug = %s", (company,))).fetchone():
                await self._add(conn, datetime.now(UTC).date(), "click", company[:100])

    @staticmethod
    async def _add(conn, day: date, kind: str, what: str) -> None:
        await conn.execute(
            """INSERT INTO traffic_count VALUES (%s, %s, %s, 1) ON CONFLICT (day, kind, what)
               DO UPDATE SET n = traffic_count.n + 1""",
            (day, kind, what),
        )


async def report(conn, days: int = 30) -> dict:
    """For the owner's /stats page."""
    daily = await (await conn.execute(
        """SELECT d::date AS day, COALESCE(v.visitors, 0) AS visitors, COALESCE(v.pages, 0) AS pages,
                  COALESCE(c.searches, 0) AS searches, COALESCE(c.clicks, 0) AS clicks
           FROM generate_series((now() AT TIME ZONE 'UTC')::date - %s::int + 1, (now() AT TIME ZONE 'UTC')::date, '1 day') d
           LEFT JOIN (SELECT day, count(*) AS visitors, sum(pages) AS pages FROM traffic_visitor GROUP BY 1) v ON v.day = d
           LEFT JOIN (SELECT day, sum(n) FILTER (WHERE kind = 'search') AS searches,
                             sum(n) FILTER (WHERE kind = 'click') AS clicks
                      FROM traffic_count GROUP BY 1) c ON c.day = d
           ORDER BY d DESC""", (days,)
    )).fetchall()  # fmt: skip
    top = {}
    for kind in ("search", "place", "click", "page"):
        top[kind] = await (await conn.execute(
            """SELECT COALESCE(c.name, t.what) AS what, sum(t.n) AS n FROM traffic_count t
               LEFT JOIN company c ON t.kind = 'click' AND c.slug = t.what
               WHERE t.kind = %s AND t.day > (now() AT TIME ZONE 'UTC')::date - %s::int GROUP BY 1 ORDER BY 2 DESC, 1 LIMIT 15""",
            (kind, days),
        )).fetchall()  # fmt: skip
    return {"days": days, "daily": daily, "top": top}
