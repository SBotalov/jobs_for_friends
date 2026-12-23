"""The only way this app talks to sources: robots.txt, rate limits, retries and an honest user agent (02 §4)."""

import asyncio
import logging
import random
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.parse import urlsplit

import httpx
from protego import Protego
from psycopg_pool import AsyncConnectionPool

from app.core.config import settings

log = logging.getLogger(__name__)

MAX_BODY = 60 * 1024 * 1024  # after decompression; Ashby sends descriptions we can't opt out of
MAX_DOWNLOAD = 500 * 1024 * 1024  # as sent, so compressed
ROBOTS_TTL = timedelta(hours=24)
ROBOTS_RETRY = timedelta(hours=1)
MAX_BACKOFF = timedelta(hours=6)
RETRY_DELAYS = (2, 8)

# Systems whose companies all share one pace and one break after a refusal. Where every company has an address of its own
# (BambooHR), we would otherwise ask the vendor for as many pages at once as it has customers. Domain -> milliseconds per request.
VENDORS = {"bamboohr.com": 2000, "rippling.com": 2000}


def vendor_of(host: str) -> str | None:
    return next((v for v in VENDORS if host == v or host.endswith(f".{v}")), None)


def pace_key(host: str) -> str:
    """The row of crawl_host that holds the pace for this host."""
    vendor = vendor_of(host)
    return f"cluster:{vendor}" if vendor else host


class FetchError(Exception):
    outcome = "network_error"

    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


class Timeout(FetchError):
    outcome = "timeout"


class HttpError(FetchError):
    outcome = "http_error"


class RateLimited(FetchError):
    outcome = "rate_limited"


class RobotsDisallowed(FetchError):
    outcome = "robots_disallowed"


class Blocked(FetchError):
    outcome = "blocked"


class Gone(FetchError):
    outcome = "gone"


@dataclass
class Fetched:
    status: int  # 200 or 304
    body: bytes
    etag: str | None
    last_modified: str | None


@dataclass
class Counter:
    requests: int = 0
    bytes: int = 0


class PoliteClient:
    def __init__(self, pool: AsyncConnectionPool, transport: httpx.AsyncBaseTransport | None = None, sleep=asyncio.sleep):
        self._pool = pool
        self._sleep = sleep
        self._locks: dict[str, asyncio.Lock] = {}
        self._robots: dict[str, tuple[datetime, Protego | None, bool]] = {}
        self._http = httpx.AsyncClient(
            transport=transport,
            headers={"User-Agent": settings().user_agent, "Accept-Encoding": "gzip, br"},
            timeout=httpx.Timeout(60, connect=10),
            follow_redirects=False,
        )

    async def aclose(self) -> None:
        await self._http.aclose()

    async def get(self, url: str, *, delay_ms: int, etag: str | None = None, last_modified: str | None = None,
                  accept: str = "application/json", redirect_is_gone: bool = False,
                  counter: Counter | None = None) -> Fetched:  # fmt: skip
        counter = counter if counter is not None else Counter()
        host = urlsplit(url).hostname or ""
        headers = {"Accept": accept}
        if etag:
            headers["If-None-Match"] = etag
        if last_modified:
            headers["If-Modified-Since"] = last_modified
        async with self._locks.setdefault(pace_key(host), asyncio.Lock()):  # one request in flight per host or vendor
            await self._ensure_host(host, delay_ms)
            if not await self._allowed(host, url, counter):
                raise RobotsDisallowed(f"robots.txt of {host} does not allow {url}")
            for attempt in range(len(RETRY_DELAYS) + 1):
                try:
                    return await self._once(host, url, headers, counter, redirect_is_gone)
                except (Timeout, HttpError, FetchError) as exc:
                    transient = type(exc) in (Timeout, FetchError) or (type(exc) is HttpError and (exc.status or 0) >= 500)
                    if not transient or attempt == len(RETRY_DELAYS):
                        raise
                    log.info("retrying %s: %s", url, exc)
                    await self._sleep(RETRY_DELAYS[attempt] + random.random())
        raise AssertionError("unreachable")

    async def download(self, url: str, path: Path, *, gap: timedelta, delay_ms: int, last_modified: str | None = None,
                       counter: Counter | None = None) -> Fetched:  # fmt: skip
        """Saves a large gzip file as it was sent. The host is then left alone for `gap`, even if this fails, so there
        is no second try. Within the gap this raises RateLimited without sending anything."""
        counter = counter if counter is not None else Counter()
        host = urlsplit(url).hostname or ""
        headers = {"Accept": "application/xml", "Accept-Encoding": "gzip"}
        if last_modified:
            headers["If-Modified-Since"] = last_modified
        async with self._locks.setdefault(host, asyncio.Lock()):
            await self._ensure_host(host, delay_ms)
            if not await self._allowed(host, url, counter):
                raise RobotsDisallowed(f"robots.txt of {host} does not allow {url}")
            await self._wait_for_slot(host)
            await self._execute("UPDATE crawl_host SET next_allowed_at = now() + %s WHERE host = %s", gap, host)
            counter.requests += 1
            try:
                async with self._http.stream("GET", url, headers=headers) as r:
                    await self._check(host, r)
                    if r.status_code == 200:
                        if r.headers.get("content-encoding") != "gzip":
                            raise HttpError(f"expected a gzip file, got {r.headers.get('content-encoding')}", 200)
                        with path.open("wb") as fh:
                            async for chunk in r.aiter_raw():
                                fh.write(chunk)
                                if fh.tell() > MAX_DOWNLOAD:
                                    raise HttpError(f"file larger than {MAX_DOWNLOAD} bytes", 200)
                    counter.bytes += r.num_bytes_downloaded
                    return Fetched(r.status_code, b"", None, r.headers.get("last-modified"))
            except httpx.TimeoutException as exc:
                raise Timeout(f"timeout: {url}") from exc
            except httpx.HTTPError as exc:
                raise FetchError(f"{type(exc).__name__}: {exc}") from exc

    async def _once(self, host: str, url: str, headers: dict, counter: Counter, redirect_is_gone: bool) -> Fetched:
        await self._wait_for_slot(host)
        counter.requests += 1
        try:
            async with self._http.stream("GET", url, headers=headers) as r:
                chunks, size = [], 0
                async for chunk in r.aiter_bytes():
                    size += len(chunk)
                    if size > MAX_BODY:
                        raise HttpError(f"body larger than {MAX_BODY} bytes", r.status_code)
                    chunks.append(chunk)
                counter.bytes += r.num_bytes_downloaded
                await self._check(host, r, redirect_is_gone)
                return Fetched(r.status_code, b"".join(chunks), r.headers.get("etag"), r.headers.get("last-modified"))
        except httpx.TimeoutException as exc:
            raise Timeout(f"timeout: {url}") from exc
        except httpx.HTTPError as exc:
            raise FetchError(f"{type(exc).__name__}: {exc}") from exc

    async def _check(self, host: str, r: httpx.Response, redirect_is_gone: bool = False) -> None:
        s = r.status_code
        if s in (200, 304):
            await self._execute("UPDATE crawl_host SET consecutive_429 = 0 WHERE host = %s AND consecutive_429 > 0",
                                pace_key(host))  # fmt: skip
            return
        if s == 429 or (s == 503 and "retry-after" in r.headers):
            await self._back_off(host, r.headers.get("retry-after"))
            raise RateLimited(f"HTTP {s}", s)
        if r.headers.get("cf-mitigated") == "challenge" or s in (401, 403):
            if vendor_of(host):  # it may mean all its companies: take a break that grows, instead of asking each of them
                await self._back_off(host, None)
            raise Blocked(f"HTTP {s}", s)
        if s in (404, 410) or (redirect_is_gone and s in (301, 302, 303, 307, 308)):
            raise Gone(f"HTTP {s}", s)
        raise HttpError(f"HTTP {s}", s)

    # --- politeness state, shared through Postgres -------------------------------------------------

    async def _ensure_host(self, host: str, delay_ms: int) -> None:
        insert = "INSERT INTO crawl_host (host, crawl_delay_ms) VALUES (%s, %s) ON CONFLICT (host) DO NOTHING"
        await self._execute(insert, host, delay_ms)
        if vendor := vendor_of(host):
            await self._execute(insert, pace_key(host), VENDORS[vendor])
            await self._execute(
                "UPDATE crawl_host SET cluster_key = %s WHERE host = %s AND cluster_key IS NULL", pace_key(host), host
            )

    async def _wait_for_slot(self, host: str) -> None:
        async with self._pool.connection() as conn:
            cur = await conn.execute(
                """WITH slot AS (
                     SELECT host, GREATEST(next_allowed_at, now(), COALESCE(backoff_until, now())) AS send_at
                     FROM crawl_host WHERE host = %s FOR UPDATE)
                   UPDATE crawl_host h SET next_allowed_at = slot.send_at + make_interval(secs => h.crawl_delay_ms / 1000.0)
                   FROM slot WHERE h.host = slot.host
                   RETURNING extract(epoch FROM slot.send_at - now())::float AS wait""",
                (pace_key(host),),
            )
            wait = (await cur.fetchone())["wait"]
        if wait > 120:  # backing off: give the target back to the scheduler instead of holding it
            raise RateLimited(f"{pace_key(host)} is backing off for {wait:.0f}s")
        if wait > 0:
            await self._sleep(wait)

    async def _back_off(self, host: str, retry_after: str | None) -> None:
        seconds = _retry_after_seconds(retry_after)
        await self._execute(
            """UPDATE crawl_host SET consecutive_429 = consecutive_429 + 1, updated_at = now(),
                 backoff_until = now() + LEAST(%s::interval,
                   COALESCE(make_interval(secs => %s), make_interval(mins => (2 ^ LEAST(consecutive_429 + 1, 9))::int)))
               WHERE host = %s""",
            MAX_BACKOFF, seconds, pace_key(host),
        )  # fmt: skip

    async def _allowed(self, host: str, url: str, counter: Counter) -> bool:
        cached = self._robots.get(host)
        now = datetime.now(UTC)
        if not cached or cached[0] <= now:
            cached = await self._load_robots(host, now, counter)
            self._robots[host] = cached
        _, rules, allow_all = cached
        if rules is None:
            return allow_all
        return rules.can_fetch(url, settings().user_agent)

    async def _load_robots(self, host: str, now: datetime, counter: Counter) -> tuple[datetime, Protego | None, bool]:
        """RFC 9309: 2xx is parsed, 4xx means no rules, anything else means stay away for now."""
        async with self._pool.connection() as conn:
            row = await (await conn.execute(
                "SELECT robots_txt, robots_status, robots_expires_at FROM crawl_host WHERE host = %s", (host,)
            )).fetchone()  # fmt: skip
        if row and row["robots_expires_at"] and row["robots_expires_at"] > now:
            return row["robots_expires_at"], *_interpret(row["robots_status"], row["robots_txt"])
        await self._wait_for_slot(host)
        counter.requests += 1
        status, text = 0, None
        try:
            r = await self._http.get(f"https://{host}/robots.txt", follow_redirects=True)
            status = r.status_code
            counter.bytes += r.num_bytes_downloaded
            if r.is_success:
                text = r.text[:500_000]
        except httpx.HTTPError as exc:
            log.warning("robots.txt of %s: %s", host, exc)
        rules, allow_all = _interpret(status, text)
        expires = now + (ROBOTS_TTL if rules or allow_all else ROBOTS_RETRY)
        robots_delay = int((rules.crawl_delay(settings().user_agent) or 0) * 1000) if rules else 0
        await self._execute(
            """UPDATE crawl_host SET robots_txt = %s, robots_status = %s, robots_fetched_at = now(),
                 robots_expires_at = %s, updated_at = now() WHERE host = %s""",
            text, status, expires, host,
        )  # fmt: skip
        await self._execute(
            """UPDATE crawl_host SET crawl_delay_ms = GREATEST(crawl_delay_ms, %s),
                 next_allowed_at = GREATEST(next_allowed_at, now() + make_interval(secs => GREATEST(crawl_delay_ms, %s) / 1000.0))
               WHERE host = %s""",
            robots_delay, robots_delay, pace_key(host),
        )  # fmt: skip
        return expires, rules, allow_all

    async def _execute(self, sql: str, *params) -> None:
        async with self._pool.connection() as conn:
            await conn.execute(sql, params)


def _interpret(status: int | None, text: str | None) -> tuple[Protego | None, bool]:
    if status and 200 <= status < 300:
        return Protego.parse(text or ""), True
    return None, bool(status and 400 <= status < 500 and status != 429)


def _retry_after_seconds(value: str | None) -> float | None:
    if not value:
        return None
    if value.strip().isdigit():
        return float(value)
    try:
        return max(0.0, (parsedate_to_datetime(value) - datetime.now(UTC)).total_seconds())
    except (TypeError, ValueError):
        return None
