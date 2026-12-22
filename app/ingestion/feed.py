"""One download that holds the jobs of many employers (Workable).

Each employer becomes a target of its own with `feed_id` set, so comparing, closing, hiding and taking down jobs work as
they do for a board. Only the download is different: it's saved to disk first, because a slow reader gets cut off, and a
separate process reads it, because that takes a minute of work and several hundred MB.
"""

import asyncio
import gzip
import json
import logging
import sys
from collections.abc import Iterator
from dataclasses import asdict
from datetime import timedelta
from pathlib import Path
from time import time
from urllib.parse import urlsplit

from psycopg import AsyncConnection
from psycopg_pool import AsyncConnectionPool

from app.catalog.companies import free_slug, unwanted_employer
from app.ingestion import snapshots
from app.ingestion.adapters import ADAPTERS
from app.ingestion.adapters.base import Adapter, Employer, SchemaError
from app.ingestion.http import Counter, Fetched, PoliteClient
from app.ingestion.models import Listing
from app.ingestion.reconcile import Changes, apply_listing, record_failures, same_listing, set_hidden, take_down
from app.normalize.job import Rates

log = logging.getLogger(__name__)

GAP = timedelta(hours=1)  # Workable answers 429 to a second download within the hour
MARGIN = timedelta(minutes=2)  # on top of GAP before the next try, so that it isn't a few seconds early
LEASE = timedelta(hours=2)  # the first load takes a while
MIN_SHARE = 0.5  # a file with less than half of the jobs we know isn't believed

MEMBER_COLUMNS = """t.id, t.company_id, t.source_id, t.external_key, t.status, t.listing_hash, t.active_job_count,
  t.last_success_at, t.last_outcome, t.adapter_config, c.name AS company_name, s.name AS source_name"""


async def sync(pool: AsyncConnectionPool, client: PoliteClient, target: dict, rates: Rates, run_id: int,
               counter: Counter) -> tuple[Changes | None, Fetched | None]:  # fmt: skip
    """Returns (None, ...) if the file hasn't changed. Employers are written one by one, so a restart loses little."""
    adapter = ADAPTERS[target["source_id"]]
    async with pool.connection() as conn:
        await conn.execute(
            "UPDATE crawl_target SET lease_expires_at = now() + %(l)s, next_crawl_at = now() + %(l)s WHERE id = %(id)s",
            {"l": LEASE, "id": target["id"]},
        )
    rows = snapshots.SNAPSHOTS / f"{target['source_id']}.feed.jsonl.gz"
    fetched = None
    if not rows.exists() or time() - rows.stat().st_mtime > GAP.total_seconds():  # else: an earlier run was interrupted
        fetched = await _download(client, adapter, target, rows, counter)
        if fetched.status == 304:
            async with pool.connection() as conn:
                cur = await conn.execute("SELECT id FROM crawl_target WHERE feed_id = %s AND status = 'active'", (target["id"],))
                await _verified(conn, [r["id"] for r in await cur.fetchall()], run_id)
            return None, fetched
    return await _apply(pool, adapter, target, rows, rates, run_id), fetched


async def until_next_download(conn: AsyncConnection, source_id: str) -> timedelta:
    """How long to wait after a download that failed: until the source may be asked again, however often it has failed.
    Asking earlier only runs into our own limit."""
    host = urlsplit(ADAPTERS[source_id].listing_url("")).hostname
    cur = await conn.execute(
        """SELECT GREATEST(next_allowed_at, COALESCE(backoff_until, now()), now()) - now() AS wait FROM crawl_host
           WHERE host = %s""", (host,)
    )  # fmt: skip
    row = await cur.fetchone()
    return (row["wait"] if row else GAP) + MARGIN


async def _download(client: PoliteClient, adapter: Adapter, target: dict, rows: Path, counter: Counter) -> Fetched:
    rows.parent.mkdir(parents=True, exist_ok=True)
    raw = rows.with_suffix(".download")  # has the descriptions, so it's emptied as soon as it has been read
    try:
        fetched = await client.download(adapter.listing_url(target["external_key"]), raw, gap=GAP,
                                        delay_ms=target["default_delay_ms"], last_modified=target["http_last_modified"],
                                        counter=counter)  # fmt: skip
        if fetched.status == 200:
            await _convert(adapter.source_id, raw, rows)
        return fetched
    finally:
        raw.unlink(missing_ok=True)


async def _convert(source_id: str, raw: Path, rows: Path) -> None:
    process = await asyncio.create_subprocess_exec(
        sys.executable, "-m", "app.ingestion.feed", source_id, str(raw), str(rows), stderr=asyncio.subprocess.PIPE
    )
    try:
        _, err = await process.communicate()
    except asyncio.CancelledError:
        process.kill()
        await process.wait()
        raise
    if process.returncode:
        raise SchemaError((err.decode("utf-8", "replace").strip().splitlines() or ["the reader stopped"])[-1][:500])


def convert(source_id: str, raw: Path, rows: Path) -> None:
    """First line: totals. Then one line per employer. Replaces `rows` only if the whole file could be read."""
    part = rows.with_suffix(".part")
    with gzip.open(raw) as xml:
        employers = list(ADAPTERS[source_id].employers(xml))
    with gzip.open(part, "wt", compresslevel=4, encoding="utf-8") as out:
        out.write(json.dumps({"employers": len(employers), "rows": sum(len(e.rows) for e in employers)}) + "\n")
        for e in employers:
            out.write(json.dumps(asdict(e), ensure_ascii=False) + "\n")
    part.replace(rows)


def _read(rows: Path) -> Iterator[Employer]:
    with gzip.open(rows, "rt", encoding="utf-8") as fh:
        next(fh)
        for line in fh:
            yield Employer(**json.loads(line))


async def _apply(pool: AsyncConnectionPool, adapter: Adapter, feed: dict, rows: Path, rates: Rates, run_id: int) -> Changes:
    async with pool.connection() as conn:
        cur = await conn.execute(
            f"""SELECT {MEMBER_COLUMNS} FROM crawl_target t JOIN company c ON c.id = t.company_id
                JOIN source s ON s.id = t.source_id WHERE t.feed_id = %s""", (feed["id"],)
        )  # fmt: skip
        members = {r["external_key"]: r for r in await cur.fetchall()}
    with gzip.open(rows, "rt", encoding="utf-8") as fh:
        totals = json.loads(fh.readline())
    known = sum(m["active_job_count"] for m in members.values())
    if totals["rows"] < MIN_SHARE * known:
        raise SchemaError(f"the feed has only {totals['rows']} rows, but {known} jobs are open")

    total, unchanged, left_out = Changes(), [], 0
    for e in _read(rows):
        member = members.pop(e.key, None)
        if member and member["status"] != "active":  # taken down or opted out
            continue
        if reason := unwanted_employer(e.name, e.website):
            left_out += 1
            if member:
                async with pool.connection() as conn:
                    await take_down(conn, member["id"], "paused", reason)
            continue
        listing = adapter.parse(e.rows)
        total.seen += len(listing.items)
        if member and same_listing(member, listing):
            unchanged.append(member["id"])
            await asyncio.sleep(0)  # lets the other crawls go on
            continue
        async with pool.connection() as conn:  # one transaction per employer
            member = member or await _add_member(conn, feed, e)
            _add(total, await _apply_one(conn, member, listing, rates, run_id))
        snapshots.save_snapshot(adapter.source_id, e.key, e.rows)
    for member in members.values():  # no longer in the feed at all
        if member["status"] == "active" and member["active_job_count"]:
            async with pool.connection() as conn:
                _add(total, await _apply_one(conn, member, Listing([], complete=True), rates, run_id))
        elif member["status"] == "active":
            unchanged.append(member["id"])
    async with pool.connection() as conn:
        await _verified(conn, unchanged, run_id)
    log.info("%s feed: %d employers, %d left out, %d unchanged; jobs seen=%d new=%d updated=%d expired=%d failed=%d",
             adapter.source_id, totals["employers"], left_out, len(unchanged), total.seen, total.new, total.updated,
             total.expired, total.failed)  # fmt: skip
    return total


async def _apply_one(conn: AsyncConnection, member: dict, listing: Listing, rates: Rates, run_id: int) -> Changes:
    held_back = bool(member["adapter_config"].get("guard_tripped"))  # a second file that agrees is enough
    ch = await apply_listing(conn, member, listing, rates, run_id, confirmed=held_back)
    await record_failures(conn, member["id"], listing, run_id)
    await conn.execute(
        """UPDATE crawl_target SET last_attempt_at = now(), last_success_at = now(), last_outcome = %s, last_change_at = now(),
             adapter_config = adapter_config || jsonb_build_object('guard_tripped', %s::boolean) WHERE id = %s""",
        ("success" if listing.complete else "partial", ch.guard_tripped, member["id"]),
    )
    return ch


def _add(total: Changes, one: Changes) -> None:
    total.new += one.new
    total.updated += one.updated
    total.expired += one.expired
    total.failed += one.failed


async def _verified(conn: AsyncConnection, ids: list[int], run_id: int) -> None:
    await conn.execute(
        """UPDATE crawl_target SET last_attempt_at = now(), last_success_at = now(), last_outcome = 'not_modified'
           WHERE id = ANY(%s)""", (ids,)
    )  # fmt: skip
    await set_hidden(conn, ids, False, run_id)


async def _add_member(conn: AsyncConnection, feed: dict, e: Employer) -> dict:
    name = e.name or e.key.partition("|")[2] or "Unknown"
    website = e.website if e.website.startswith(("http://", "https://")) else None
    company = (await (await conn.execute(
        "INSERT INTO company (slug, name, website_url) VALUES (%s, %s, %s) RETURNING id",
        (await free_slug(conn, name), name, website),
    )).fetchone())["id"]  # fmt: skip
    cur = await conn.execute(
        f"""WITH t AS (
              INSERT INTO crawl_target (company_id, source_id, external_key, endpoint_url, host, status, tier, min_interval,
                discovered_via, feed_id)
              SELECT %s, source_id, %s, endpoint_url, host, 'active', tier, min_interval, 'feed', id
              FROM crawl_target WHERE id = %s RETURNING *)
            SELECT {MEMBER_COLUMNS} FROM t JOIN company c ON c.id = t.company_id JOIN source s ON s.id = t.source_id""",
        (company, e.key, feed["id"]),
    )
    return await cur.fetchone()


if __name__ == "__main__":
    try:
        convert(sys.argv[1], Path(sys.argv[2]), Path(sys.argv[3]))
    except (SchemaError, EOFError, OSError) as exc:
        sys.exit(f"{type(exc).__name__}: {exc}")
