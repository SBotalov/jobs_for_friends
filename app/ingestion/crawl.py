"""One crawl run: fetch a board, compare it with what we have, and write the difference (02 §8)."""

import html
import json
import logging
import random
import re
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import quote

from psycopg import AsyncConnection
from psycopg_pool import AsyncConnectionPool

from app.catalog.companies import free_slug, looks_internal, unwanted_employer
from app.core.config import settings
from app.ingestion import feed
from app.ingestion.adapters import ADAPTERS
from app.ingestion.adapters.base import SchemaError
from app.ingestion.http import Counter, FetchError, Gone, PoliteClient
from app.ingestion.models import Listing
from app.ingestion.reconcile import (
    TARGET_COLUMNS,
    apply_listing,
    expire,
    load_target,
    note_updates,
    record_failures,
    refresh_clusters,
    refresh_counts,
    same_listing,
    set_hidden,
)
from app.ingestion.snapshots import load_snapshot, save_snapshot
from app.normalize.job import Rates

log = logging.getLogger(__name__)

LEASE = timedelta(minutes=15)
RECHECK = timedelta(minutes=15)  # after the mass-drop guard held something back
MAX_RETRY = timedelta(hours=6)
GONE_AFTER = 3  # days in a row a board must be missing before its jobs expire
# A board with no jobs at its first check rests and is looked at once a week, until it has one. Most of them are no longer
# used, so checking them every few hours would only cost requests. Housekeeping wakes them when the week is up.
EMPTY, REST = "no jobs yet", timedelta(days=7)
# So does a new board whose job pages don't open: companies switch their pages off at the job system and back on.
DEAD_PAGES = "the job pages return 404"


class ContactMissing(Exception):
    pass


class NotForListing(FetchError):
    """A board that answers but shouldn't be shown: its job pages are switched off, or it's meant for employees only."""

    outcome = "gone"


async def require_contact(conn: AsyncConnection) -> None:
    """Site owners must be able to reach whoever runs a crawl of this size (09 Q1)."""
    n = (await (await conn.execute("SELECT count(*) AS n FROM crawl_target WHERE status = 'active'")).fetchone())["n"]
    limit = settings().max_targets_without_contact
    if n > limit and not settings().crawler_contact and not settings().allow_no_contact:
        raise ContactMissing(
            f"{n} boards are active. Set CRAWLER_CONTACT in .env before crawling more than {limit}, or ALLOW_NO_CONTACT=true."
        )


async def claim(pool: AsyncConnectionPool, limit: int, worker: str, source_id: str | None = None) -> list[dict[str, Any]]:
    async with pool.connection() as conn:
        await require_contact(conn)
        cur = await conn.execute(
            f"""WITH due AS (
                  SELECT t.id FROM crawl_target t JOIN source s ON s.id = t.source_id
                  WHERE t.status = 'active' AND t.feed_id IS NULL AND s.enabled AND t.next_crawl_at <= now() AND t.source_id = COALESCE(%s, t.source_id)
                  ORDER BY t.tier, t.next_crawl_at LIMIT %s FOR UPDATE OF t SKIP LOCKED),
                leased AS (
                  UPDATE crawl_target t SET lease_owner = %s, lease_expires_at = now() + %s, next_crawl_at = now() + %s
                  FROM due WHERE t.id = due.id RETURNING t.id)
                SELECT {TARGET_COLUMNS} FROM crawl_target t
                JOIN leased ON leased.id = t.id JOIN source s ON s.id = t.source_id LEFT JOIN company c ON c.id = t.company_id""",
            (source_id, limit, worker, LEASE, LEASE),
        )  # fmt: skip
        return await cur.fetchall()


async def release(pool: AsyncConnectionPool, worker: str) -> None:
    """Gives unfinished boards back when the worker stops, so they don't wait for their lease to run out."""
    async with pool.connection() as conn:
        await conn.execute(
            """UPDATE crawl_target SET lease_owner = NULL, lease_expires_at = NULL, next_crawl_at = now()
               WHERE lease_owner = %s""",
            (worker,),
        )


async def crawl(pool: AsyncConnectionPool, client: PoliteClient, target: dict[str, Any], rates: Rates,
                worker: str = "cli") -> str:  # fmt: skip
    """Returns the outcome. Never raises for a problem with the source itself."""
    adapter = ADAPTERS[target["source_id"]]
    started, counter = datetime.now(UTC), Counter()
    key = f"{target['source_id']}:{target['external_key']}"
    async with pool.connection() as conn:
        run_id = (await (await conn.execute(
            "INSERT INTO crawl_run (target_id, started_at, worker_id) VALUES (%s, %s, %s) RETURNING id",
            (target["id"], started, worker),
        )).fetchone())["id"]  # fmt: skip

    try:
        if adapter.is_feed:
            changes, fetched = await feed.sync(pool, client, target, rates, run_id, counter)
            outcome = "success" if changes else "not_modified"
            async with pool.connection() as conn:
                await _finish(conn, target, run_id, started, outcome, counter, changes=changes, seen=changes.seen if changes else 0,
                              last_modified=fetched and fetched.last_modified)  # fmt: skip
            return outcome
        recheck = target["status_reason"] == DEAD_PAGES  # woken after its job pages didn't open, even if it was once fine
        fetched = await client.get(adapter.listing_url(target["external_key"]), delay_ms=target["default_delay_ms"],
                                   etag=None if recheck else target["http_etag"],  # "not modified" would skip the check
                                   last_modified=None if recheck else target["http_last_modified"],
                                   redirect_is_gone=adapter.redirect_is_gone, counter=counter)  # fmt: skip
        if fetched.status == 304:
            async with pool.connection() as conn:
                await set_hidden(conn, [target["id"]], False, run_id)
                await _finish(conn, target, run_id, started, "not_modified", counter)
                await _rest_if_empty(conn, target, empty=not target["active_job_count"])
            log.info("%s not modified", key)
            return "not_modified"

        payload = adapter.strip(_decode(fetched.body))
        listing = with_job_links(adapter.parse(payload, target["external_key"]), target["adapter_config"].get("job_link"))
        save_snapshot(target["source_id"], target["external_key"], payload)
        if looks_internal(target["external_key"], listing.company_name):
            raise NotForListing("an internal, referral, test or reposting board")
        if (
            adapter.checks_job_pages
            and (target["last_success_at"] is None or recheck)
            and await _links_are_dead(client, listing, counter, strict=recheck)
        ):
            link = None if target["adapter_config"].get("job_link") else adapter.fallback_link(target["external_key"])
            if not link or await _links_are_dead(client, with_job_links(listing, link), counter, strict=recheck):
                raise NotForListing(DEAD_PAGES)
            async with pool.connection() as conn:
                await conn.execute(
                    "UPDATE crawl_target SET adapter_config = adapter_config || jsonb_build_object('job_link', %s::text) WHERE id = %s",
                    (link, target["id"]),
                )
            target = {**target, "adapter_config": {**target["adapter_config"], "job_link": link}}
            listing = with_job_links(listing, link)
        name_page = adapter.name_page(target["external_key"], listing) if target["adapter_config"].get("name_pending") else None
        if name_page:
            name = _tidy(listing.company_name) or await _board_name(client, name_page, target, counter)
            if reason := unwanted_employer(name or target["company_name"], ""):  # a board's address says little about that
                raise NotForListing(reason)
            async with pool.connection() as conn:
                target = await _set_name(conn, target, name)
        return await store(pool, target, listing, rates, run_id, started, counter, fetched.etag, fetched.last_modified)
    except FetchError as exc:
        async with pool.connection() as conn:
            await _failed(conn, target, run_id, started, counter, exc)
        log.warning("%s %s: %s", key, exc.outcome, exc)
        return exc.outcome
    except SchemaError as exc:
        async with pool.connection() as conn:
            await _parse_error(conn, target, run_id, started, counter, exc)
        log.error("%s parse error: %s", key, exc)
        return "parse_error"


async def store(pool: AsyncConnectionPool, target: dict, listing: Listing, rates: Rates, run_id: int, started: datetime,
                counter: Counter, etag: str | None = None, last_modified: str | None = None) -> str:  # fmt: skip
    async with pool.connection() as conn:  # one transaction: the old state or the new one, never half a diff
        if same_listing(target, listing):
            await set_hidden(conn, [target["id"]], False, run_id)
            await note_updates(conn, target["id"], listing.items)
            await _finish(conn, target, run_id, started, "success", counter, etag=etag, last_modified=last_modified,
                          seen=len(listing.items))  # fmt: skip
            await _rest_if_empty(conn, target, empty=listing.complete and not listing.items)
            return "success"
        ch = await apply_listing(conn, target, listing, rates, run_id, confirmed=target["guard_tripped"])
        await record_failures(conn, target["id"], listing, run_id)
        outcome = "success" if listing.complete else "partial"
        if not listing.complete or ch.guard_tripped:  # a 304 next time would hide that something is still open
            etag = last_modified = None
        await _finish(conn, target, run_id, started, outcome, counter, etag=etag, last_modified=last_modified, changes=ch,
                      seen=ch.seen, complete=listing.complete)  # fmt: skip
        await _rest_if_empty(conn, target, empty=listing.complete and not listing.items)
    log.info("%s:%s %s seen=%d new=%d updated=%d expired=%d failed=%d%s", target["source_id"], target["external_key"], outcome,
             ch.seen, ch.new, ch.updated, ch.expired, ch.failed, " GUARD" if ch.guard_tripped else "")  # fmt: skip
    return outcome


async def replay(pool: AsyncConnectionPool, target_id: int, rates: Rates) -> str | None:
    """Re-process the saved response with the current rules. Makes no request, and doesn't count as a check."""
    async with pool.connection() as conn:
        target = await load_target(conn, target_id)
    payload = load_snapshot(target["source_id"], target["external_key"])
    if payload is None:
        return None
    listing = ADAPTERS[target["source_id"]].parse(payload, target["external_key"])
    listing.complete = False  # an old response says nothing about what is closed now
    async with pool.connection() as conn:
        known = await (await conn.execute(
            "SELECT external_id FROM job_posting WHERE target_id = %s AND status IN ('active', 'hidden')", (target_id,)
        )).fetchall()  # fmt: skip
        ids = {r["external_id"] for r in known}
        listing.items = [j for j in listing.items if j.external_id in ids]
        ch = await apply_listing(conn, target, listing, rates, run_id=None, force=True)
        # Otherwise the next crawl would compare against a listing processed with the old rules.
        await conn.execute("UPDATE crawl_target SET http_etag = NULL, http_last_modified = NULL WHERE id = %s", (target_id,))
    return f"updated={ch.updated}"


# --- bookkeeping -------------------------------------------------------------------------------------


def _decode(body: bytes) -> Any:
    try:
        return json.loads(body)
    except ValueError as exc:
        raise SchemaError(f"not JSON: {body[:80]!r}") from exc


async def _finish(conn: AsyncConnection, target: dict, run_id: int, started: datetime, outcome: str, counter: Counter, *,
                  etag: str | None = None, last_modified: str | None = None, changes=None, seen: int = 0,
                  complete: bool = True) -> None:  # fmt: skip
    guard = bool(changes and changes.guard_tripped)
    wait = RECHECK if guard or outcome == "partial" else target["min_interval"] * (0.9 + 0.1 * random.random())
    if outcome == "partial":  # jobs we couldn't read stay as they are; looking again soon won't fix them
        wait = target["min_interval"]
    if outcome == "not_modified":  # the validators we sent are still the right ones
        etag, last_modified = target["http_etag"], target["http_last_modified"]
    changed = bool(changes and (changes.new or changes.updated or changes.expired))
    await conn.execute(
        """UPDATE crawl_target SET last_attempt_at = %(started)s, last_success_at = now(), last_outcome = %(outcome)s,
             last_change_at = CASE WHEN %(changed)s THEN now() ELSE last_change_at END,
             http_etag = %(etag)s, http_last_modified = %(lm)s,
             consecutive_failures = 0, lease_owner = NULL, lease_expires_at = NULL, next_crawl_at = %(next)s
           WHERE id = %(id)s""",
        {"started": started, "outcome": outcome, "changed": changed, "etag": etag, "lm": last_modified,
         "next": started + wait, "id": target["id"]},
    )  # fmt: skip
    await conn.execute(
        """UPDATE crawl_run SET finished_at = now(), outcome = %s, http_status = %s, requests = %s, bytes_received = %s,
             listing_complete = %s, jobs_seen = %s, jobs_new = %s, jobs_updated = %s, jobs_expired = %s, jobs_failed = %s,
             guard_tripped = %s WHERE id = %s AND started_at = %s""",
        (outcome, 304 if outcome == "not_modified" else 200, counter.requests, counter.bytes, complete, seen,
         *((changes.new, changes.updated, changes.expired, changes.failed) if changes else (0, 0, 0, 0)), guard, run_id, started),
    )  # fmt: skip


async def _rest_if_empty(conn: AsyncConnection, target: dict, empty: bool) -> None:
    """After a check: a board that was empty at its first check, or at its weekly one, rests for another week. One that
    has jobs again, or whose job pages open again, is checked as often as the others."""
    resting = target["status_reason"] in (EMPTY, DEAD_PAGES)
    if empty and (target["last_success_at"] is None or resting):
        await conn.execute(
            "UPDATE crawl_target SET status = 'paused', status_reason = %s, next_crawl_at = now() + %s WHERE id = %s",
            (EMPTY, REST * (0.9 + 0.1 * random.random()), target["id"]),
        )
    elif resting and not empty:
        await conn.execute("UPDATE crawl_target SET status_reason = NULL WHERE id = %s", (target["id"],))


async def _failed(conn: AsyncConnection, target: dict, run_id: int, started: datetime, counter: Counter, exc: FetchError) -> None:
    n = target["consecutive_failures"] + 1
    status, reason, wait = None, None, min(RECHECK * 2 ** (n - 1), target["min_interval"], MAX_RETRY)
    if ADAPTERS[target["source_id"]].is_feed:
        wait = await feed.until_next_download(conn, target["source_id"])
    if isinstance(exc, NotForListing):
        status, reason = "paused", str(exc)
        if reason == DEAD_PAGES:
            wait = REST * (0.9 + 0.1 * random.random())
    elif isinstance(exc, Gone):
        wait = timedelta(hours=24)
        if target["last_success_at"] is None or target["status_reason"] == EMPTY:  # it has no jobs to close
            status, reason = "dead", "no such board"
        elif n >= GONE_AFTER:
            rows = await (await conn.execute(
                "SELECT id FROM job_posting WHERE target_id = %s AND status IN ('active', 'hidden')", (target["id"],)
            )).fetchall()  # fmt: skip
            await refresh_clusters(conn, await expire(conn, [r["id"] for r in rows], "source_gone", run_id))
            await refresh_counts(conn, target["id"], target["company_id"])
    elif exc.outcome in ("robots_disallowed", "blocked"):
        wait = timedelta(hours=24)
        status, reason = ("paused", "robots") if exc.outcome == "robots_disallowed" else ("quarantined", str(exc))
    await _record_failure(conn, target, run_id, started, counter, exc.outcome, exc.status, str(exc), n, wait, status, reason)


async def _parse_error(
    conn: AsyncConnection, target: dict, run_id: int, started: datetime, counter: Counter, exc: Exception
) -> None:
    n = target["consecutive_failures"] + 1
    await conn.execute(
        """INSERT INTO ingest_error (target_id, stage, error_class, message, crawl_run_id)
           VALUES (%s, 'parse', %s, %s, %s) ON CONFLICT (target_id, stage, external_id, error_class) DO UPDATE SET
             occurrences = ingest_error.occurrences + 1, last_seen_at = now(), message = EXCLUDED.message""",
        (target["id"], type(exc).__name__, str(exc), run_id),
    )
    status = ("quarantined", "parse errors") if n >= 3 else (None, None)
    await _record_failure(
        conn, target, run_id, started, counter, "parse_error", 200, str(exc), n, target["min_interval"], *status
    )


async def _record_failure(conn: AsyncConnection, target: dict, run_id: int, started: datetime, counter: Counter, outcome: str,
                          http_status: int | None, message: str, failures: int, wait: timedelta, status: str | None,
                          reason: str | None) -> None:  # fmt: skip
    await conn.execute(
        """UPDATE crawl_target SET last_attempt_at = %s, last_outcome = %s, consecutive_failures = %s,
             status = COALESCE(%s::target_status, status), status_reason = COALESCE(%s, status_reason),
             lease_owner = NULL, lease_expires_at = NULL, next_crawl_at = now() + %s WHERE id = %s""",
        (started, outcome, failures, status, reason, wait, target["id"]),
    )
    await conn.execute(
        """UPDATE crawl_run SET finished_at = now(), outcome = %s, http_status = %s, requests = %s, bytes_received = %s,
             error_code = %s, error_detail = %s WHERE id = %s AND started_at = %s""",
        (outcome, http_status, counter.requests, counter.bytes, outcome, message[:500], run_id, started),
    )


def with_job_links(listing: Listing, link: str | None) -> Listing:
    """A board's jobs can link elsewhere than the job system says: `link` is a pattern with {id} for the job's id, kept in
    the board's adapter_config as job_link."""
    if not link:
        return listing
    jobs = [j.model_copy(update={"source_url": link.replace("{id}", quote(j.external_id, safe=""))}) for j in listing.items]
    return replace(listing, items=jobs)


async def _links_are_dead(client: PoliteClient, listing: Listing, counter: Counter, strict: bool = False) -> bool:
    """Opens up to two job pages of a new board. Only a plain 'not found' on both counts: many sites refuse bots. A board
    whose pages were found dead before (`strict`) needs one that opens."""
    for job in listing.items[:2]:
        try:
            await client.get(job.source_url, delay_ms=1000, accept="text/html", counter=counter)
        except Gone:
            continue
        except FetchError:
            if strict:
                continue
            return False
        return False
    return bool(listing.items)


# --- company name, read once ---------------------------------------------------------------------------


async def _board_name(client: PoliteClient, url: str, target: dict, counter: Counter) -> str | None:
    try:
        page = await client.get(url, delay_ms=1000, accept="text/html,application/json",
                                counter=counter)  # fmt: skip
    except FetchError as exc:
        log.info("no name for %s: %s", target["external_key"], exc)
        return None
    return parse_board_name(page.body.decode("utf-8", "replace"))


def parse_board_name(text: str) -> str | None:
    if text.startswith("{"):
        data = json.loads(text)
        return _tidy(data.get("companyName") or data.get("name") or (data.get("result") or {}).get("name"))
        # Rippling (where "name" is a job's title), Greenhouse, BambooHR
    m = re.search(r"<title[^>]*>(.*?)</title>", text, re.S | re.I)
    return _tidy(html.unescape(m[1])) if m else None


def _tidy(name: str | None) -> str | None:
    """'Linear Jobs' -> 'Linear', 'Wolt - English' -> 'Wolt'"""
    name = " ".join((name or "").split())
    name = re.sub(r"^(?:careers|jobs) at\s+|\s*\((?:production|external|public|careers)\)$", "", name, flags=re.I)
    name = re.sub(r"\s+(?:[-–|]\s+(?:english|global|international|careers|jobs)|jobs|careers|job board)$", "", name, flags=re.I)
    return name if 0 < len(name) <= 100 and name.lower() not in ("jobs", "careers", "not found") else None


async def _set_name(conn: AsyncConnection, target: dict, name: str | None) -> dict:
    """The name from the source replaces the one guessed from the board's address. Happens before any job is shown."""
    name = name or target["company_name"]
    twin = await _same_company(conn, target, name)
    if twin:
        await conn.execute(
            "UPDATE crawl_target SET company_id = %s, adapter_config = adapter_config - 'name_pending' WHERE id = %s",
            (twin["id"], target["id"]),
        )
        await conn.execute("DELETE FROM company WHERE id = %s", (target["company_id"],))
        return {**target, "company_id": twin["id"], "company_name": twin["name"]}
    slug = await free_slug(conn, name, target["company_id"])
    await conn.execute("UPDATE company SET name = %s, slug = %s WHERE id = %s", (name, slug, target["company_id"]))
    await conn.execute("UPDATE crawl_target SET adapter_config = adapter_config - 'name_pending' WHERE id = %s", (target["id"],))
    await conn.execute(
        """INSERT INTO search_outbox (index_name, entity_id, op)
           SELECT 'jobs', id, 'upsert' FROM dedup_cluster WHERE company_id = %s""", (target["company_id"],)
    )  # fmt: skip
    return {**target, "company_name": name}


async def _same_company(conn: AsyncConnection, target: dict, name: str) -> dict | None:
    """A company that moved from one system to another has two boards. Same name and same board address on another
    system means the same company; the same name alone doesn't ("Mercury" is several companies)."""
    cur = await conn.execute(
        """SELECT c.id, c.name FROM crawl_target t JOIN company c ON c.id = t.company_id
           WHERE t.source_id <> %s AND c.id <> %s AND lower(c.name) = lower(%s)
             AND regexp_replace(lower(t.external_key), '[^a-z0-9]', '', 'g') = regexp_replace(lower(%s), '[^a-z0-9]', '', 'g')
             AND NOT t.adapter_config ? 'name_pending'
           LIMIT 1""",
        (target["source_id"], target["company_id"], name, target["external_key"]),
    )
    return await cur.fetchone()
