"""Turns one listing into database changes, in one transaction (02 §5-6)."""

from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from itertools import zip_longest
from typing import Any

from psycopg import AsyncConnection

from app.ingestion.models import Listing, SourceJob
from app.normalize.job import (
    NORMALIZER_VERSION,
    NormalizedJob,
    Rates,
    cluster_key,
    content_hash,
    listing_hash,
    normalize,
)

TARGET_COLUMNS = """t.id, t.company_id, t.source_id, t.external_key, t.endpoint_url, t.status_reason, t.min_interval, t.http_etag,
  t.http_last_modified, t.listing_hash, t.consecutive_failures, t.active_job_count, t.last_success_at, t.adapter_config,
  t.last_outcome, c.name AS company_name, s.name AS source_name, s.default_delay_ms,
  COALESCE((SELECT r.guard_tripped FROM crawl_run r WHERE r.target_id = t.id AND r.outcome IN ('success', 'partial')
            ORDER BY r.started_at DESC LIMIT 1), false) AS guard_tripped"""

GUARD_SHARE, GUARD_MIN = 0.5, 20  # mass-drop guard: more than half the board and more than 20 jobs
MASS_UPDATE, MASS_GAP = 10, timedelta(seconds=10)  # this many jobs, each updated within seconds of the one before
AWAY = timedelta(days=1)  # a job that is gone for less time wasn't posted again: some lists drop jobs for a few hours


@dataclass
class Changes:
    seen: int = 0
    new: int = 0
    updated: int = 0
    expired: int = 0
    failed: int = 0
    guard_tripped: bool = False
    clusters: set[int] = field(default_factory=set)


async def apply_listing(conn: AsyncConnection, target: dict[str, Any], listing: Listing, rates: Rates,
                        run_id: int | None, *, confirmed: bool = False,
                        force: bool = False) -> Changes:  # fmt: skip
    """`target` is the crawl_target row joined with the company and source names. The caller owns the transaction.

    Jobs missing from an incomplete listing are never expired. A complete listing that would expire most of the
    board only adds and updates, until a second listing agrees (`confirmed`). `force` rewrites unchanged jobs too.
    """
    jobs = {j.external_id: j for j in listing.items}
    hashes = {ext: content_hash(j) for ext, j in jobs.items()}
    out = Changes(seen=len(jobs), failed=len(listing.failures))

    rows = await (await conn.execute(
        "SELECT id, external_id, status, content_hash, cluster_id, expired_at FROM job_posting WHERE target_id = %s", (target["id"],)
    )).fetchall()  # fmt: skip
    stored = {r["external_id"]: r for r in rows}
    back = []

    for ext, job in jobs.items():
        old = stored.get(ext)
        if old and old["status"] == "removed":  # taken down; never comes back by itself
            continue
        if old and old["status"] == "active" and bytes(old["content_hash"]) == hashes[ext] and not force:
            continue
        normalized = normalize(job, rates)
        job_id, event = await _save(conn, target, normalized, hashes[ext], old, run_id)
        cluster = await _assign_cluster(conn, target["company_id"], job_id, normalized.cluster_key)
        out.clusters |= {c for c in (cluster, old and old["cluster_id"]) if c}
        out.new += event == "created"
        out.updated += event != "created"
        if reappeared(target, job, old):
            back.append(job_id)
        await _event(conn, job_id, event, run_id)

    live = [r for r in rows if r["status"] in ("active", "hidden")]
    missing = [r for r in live if r["external_id"] not in jobs]
    if listing.complete and missing:
        if len(missing) > GUARD_MIN and len(missing) > GUARD_SHARE * len(live) and not confirmed:
            out.guard_tripped = True
        else:
            out.clusters |= await expire(conn, [r["id"] for r in missing], "missing_from_listing", run_id)
            out.expired = len(missing)

    if not (len(back) > GUARD_MIN and len(back) > GUARD_SHARE * len(jobs)):  # a whole board that returns had a fault
        await conn.execute("UPDATE job_posting SET refreshed_at = now() WHERE id = ANY(%s)", (back,))
    await refresh_clusters(conn, out.clusters)
    await note_updates(conn, target["id"], listing.items)
    await refresh_counts(conn, target["id"], target["company_id"])
    # A held-back or partial listing must be looked at again, even if it comes back unchanged.
    digest = listing_hash(hashes) if listing.complete and not out.guard_tripped else None
    await conn.execute("UPDATE crawl_target SET listing_hash = %s WHERE id = %s", (digest, target["id"]))
    return out


def same_listing(target: dict[str, Any], listing: Listing) -> bool:
    if not listing.complete or target["listing_hash"] is None:
        return False
    return bytes(target["listing_hash"]) == listing_hash({j.external_id: content_hash(j) for j in listing.items})


def reappeared(target: dict[str, Any], job: SourceJob, old: dict[str, Any] | None) -> bool:
    """The job is on the board again after it was closed, whatever date the source gives. That counts as an update.

    If we don't know the job, its date tells: it was posted long before our last check, which didn't find it.
    """
    if old:
        return old["status"] == "expired" and datetime.now(UTC) - old["expired_at"] >= AWAY
    last_check = target["last_success_at"] if target["last_outcome"] != "partial" else None
    return bool(last_check and job.posted_at and last_check - job.posted_at >= AWAY)


def own_updates(jobs: list[SourceJob]) -> dict[str, datetime]:
    """When each job was last updated, where that says something about the job: it was edited or posted again.

    Left out are mass updates, when a company touches many jobs at once, and updates on the day a job was posted.
    """
    out: dict[str, datetime] = {}
    batch: list[SourceJob] = []
    dated = sorted((j for j in jobs if j.source_updated_at), key=lambda j: j.source_updated_at)
    for job, following in zip_longest(dated, dated[1:]):
        batch.append(job)
        if following and following.source_updated_at - job.source_updated_at <= MASS_GAP:
            continue
        if len(batch) < MASS_UPDATE:
            out |= {j.external_id: j.source_updated_at for j in batch
                    if not j.posted_at or j.source_updated_at - j.posted_at >= timedelta(days=1)}  # fmt: skip
        batch = []
    return out


async def note_updates(conn: AsyncConnection, target_id: int, jobs: list[SourceJob]) -> None:
    """Keeps `refreshed_at` current, also for jobs whose facts stayed the same. A mass update leaves the date as it was."""
    updates = own_updates(jobs)
    if not updates:
        return
    cur = await conn.execute(
        """UPDATE job_posting j SET refreshed_at = n.at FROM unnest(%s::text[], %s::timestamptz[]) AS n (external_id, at)
           WHERE j.target_id = %s AND j.external_id = n.external_id AND (j.refreshed_at IS NULL OR j.refreshed_at < n.at)
           RETURNING j.cluster_id""",
        (list(updates), list(updates.values()), target_id),
    )
    if clusters := {r["cluster_id"] for r in await cur.fetchall() if r["cluster_id"]}:
        await enqueue(conn, sorted(clusters))


async def _save(conn: AsyncConnection, target: dict, n: NormalizedJob, digest: bytes, old: dict | None,
                run_id: int) -> tuple[int, str]:  # fmt: skip
    j = n.source
    pay = n.salaries[0] if n.salaries else None
    cur = await conn.execute(
        """INSERT INTO job_posting (target_id, source_id, company_id, external_id, source_url, attribution, title_raw,
             department_raw, employment_type_raw, title_normalized, seniority, employment_types, workplace, remote_scope,
             language, salary_min_usd_year, salary_max_usd_year, posted_at, source_updated_at, content_hash,
             quality_flags, normalizer_version, last_crawl_run_id)
           VALUES (%(target_id)s, %(source_id)s, %(company_id)s, %(external_id)s, %(source_url)s, %(attribution)s,
             %(title_raw)s, %(department_raw)s, %(employment_type_raw)s, %(title_normalized)s, %(seniority)s,
             %(employment_types)s::employment_type[], %(workplace)s, %(remote_scope)s, %(language)s, %(usd_min)s, %(usd_max)s,
             %(posted_at)s, %(source_updated_at)s, %(content_hash)s, %(quality_flags)s, %(version)s, %(run_id)s)
           ON CONFLICT (target_id, external_id) DO UPDATE SET
             status = 'active', status_reason = NULL, expired_at = NULL, source_url = EXCLUDED.source_url,
             attribution = EXCLUDED.attribution, title_raw = EXCLUDED.title_raw, department_raw = EXCLUDED.department_raw,
             employment_type_raw = EXCLUDED.employment_type_raw, title_normalized = EXCLUDED.title_normalized,
             seniority = EXCLUDED.seniority, employment_types = EXCLUDED.employment_types, workplace = EXCLUDED.workplace,
             remote_scope = EXCLUDED.remote_scope, language = EXCLUDED.language,
             salary_min_usd_year = EXCLUDED.salary_min_usd_year, salary_max_usd_year = EXCLUDED.salary_max_usd_year,
             posted_at = EXCLUDED.posted_at, source_updated_at = EXCLUDED.source_updated_at,
             content_hash = EXCLUDED.content_hash, quality_flags = EXCLUDED.quality_flags,
             normalizer_version = EXCLUDED.normalizer_version, last_crawl_run_id = EXCLUDED.last_crawl_run_id
           RETURNING id""",
        {
            "target_id": target["id"], "source_id": target["source_id"], "company_id": target["company_id"],
            "external_id": j.external_id, "source_url": j.source_url,
            "attribution": f"{target['company_name']} careers (via {target['source_name']})",
            "title_raw": j.title, "department_raw": j.department_raw, "employment_type_raw": j.employment_type_raw,
            "title_normalized": n.title_normalized, "seniority": n.seniority, "employment_types": n.employment_types,
            "workplace": n.workplace, "remote_scope": n.remote_scope, "language": j.language_raw,
            "usd_min": pay and pay.min_usd_year, "usd_max": pay and pay.max_usd_year, "posted_at": j.posted_at,
            "source_updated_at": j.source_updated_at, "content_hash": digest, "quality_flags": n.quality_flags,
            "version": NORMALIZER_VERSION, "run_id": run_id,
        },
    )  # fmt: skip
    job_id = (await cur.fetchone())["id"]
    if old:
        await conn.execute("DELETE FROM job_posting_location WHERE job_id = %s", (job_id,))
        await conn.execute("DELETE FROM job_salary WHERE job_id = %s", (job_id,))
    async with conn.cursor() as cur:
        await cur.executemany(
            "INSERT INTO job_posting_location (job_id, ordinal, raw, place_id, method) VALUES (%s, %s, %s, %s, %s)",
            [(job_id, i, r.raw, r.place.id if r.place else None, "rule" if r.place else None) for i, r in enumerate(n.locations)],
        )
        await cur.executemany(
            """INSERT INTO job_salary (job_id, ordinal, currency, period, min_amount, max_amount, method, raw,
                 min_usd_year, max_usd_year, fx_date) VALUES (%s, %s, %s, %s, %s, %s, 'structured', %s, %s, %s, current_date)""",
            [(job_id, i, s.stated.currency, s.stated.period, s.stated.min_amount, s.stated.max_amount, s.stated.raw,
              s.min_usd_year, s.max_usd_year) for i, s in enumerate(n.salaries)],
        )  # fmt: skip
    event = "created" if old is None else "reactivated" if old["status"] == "expired" else \
        "unhidden" if old["status"] == "hidden" else "updated"  # fmt: skip
    return job_id, event


async def _assign_cluster(conn: AsyncConnection, company_id: int, job_id: int, key: bytes) -> int:
    """Same cleaned title, level and workplace at one company means one card, with a link per posting (04 §9)."""
    cur = await conn.execute(
        """WITH c AS (
             INSERT INTO dedup_cluster (company_id, cluster_key) VALUES (%s, %s)
             ON CONFLICT (company_id, cluster_key) DO UPDATE SET updated_at = now() RETURNING id)
           UPDATE job_posting SET cluster_id = c.id FROM c WHERE job_posting.id = %s RETURNING cluster_id""",
        (company_id, key, job_id),
    )
    return (await cur.fetchone())["cluster_id"]


async def set_hidden(conn: AsyncConnection, target_ids: list[int], hidden: bool, run_id: int | None = None) -> int:
    """Hide the jobs of boards we couldn't check in time, or show them again after a successful check."""
    old, new, reason, event = ("active", "hidden", "unverified", "hidden") if hidden else ("hidden", "active", None, "unhidden")
    cur = await conn.execute(
        """UPDATE job_posting SET status = %s, status_reason = %s WHERE target_id = ANY(%s) AND status = %s
           AND (%s OR status_reason = 'unverified') RETURNING id, target_id, company_id, cluster_id""",
        (new, reason, target_ids, old, hidden),
    )
    rows = await cur.fetchall()
    for r in rows:
        await _event(conn, r["id"], event, run_id)
    # A hidden job leaves its group's count, so a group with no visible job is dropped like an expired one.
    if not hidden:
        for company_id, group in _by(rows, "company_id").items():
            await _regroup(conn, company_id, [r["id"] for r in group])
    else:
        await refresh_clusters(conn, {r["cluster_id"] for r in rows if r["cluster_id"]})
    for target_id, company_id in {(r["target_id"], r["company_id"]) for r in rows}:
        await refresh_counts(conn, target_id, company_id)
    return len(rows)


async def _regroup(conn: AsyncConnection, company_id: int, job_ids: list[int]) -> None:
    cur = await conn.execute(
        "SELECT id, title_normalized, seniority::text, workplace::text FROM job_posting WHERE id = ANY(%s)", (job_ids,)
    )
    clusters = set()
    for r in await cur.fetchall():
        key = cluster_key(r["title_normalized"], r["seniority"], r["workplace"])
        clusters.add(await _assign_cluster(conn, company_id, r["id"], key))
    await refresh_clusters(conn, clusters)


def _by(rows: list[dict], key: str) -> dict[Any, list[dict]]:
    out: dict[Any, list[dict]] = {}
    for r in rows:
        out.setdefault(r[key], []).append(r)
    return out


async def expire(conn: AsyncConnection, job_ids: list[int], reason: str, run_id: int | None) -> set[int]:
    cur = await conn.execute(
        """UPDATE job_posting SET status = 'expired', status_reason = %s, expired_at = now(), last_crawl_run_id = %s
           WHERE id = ANY(%s) AND status IN ('active', 'hidden') RETURNING id, cluster_id""",
        (reason, run_id, job_ids),
    )
    rows = await cur.fetchall()
    for r in rows:
        await _event(conn, r["id"], "expired", run_id)
    return {r["cluster_id"] for r in rows if r["cluster_id"]}


async def refresh_clusters(conn: AsyncConnection, cluster_ids: set[int]) -> None:
    """Recount members, pick the card's main posting, drop empty groups, and queue all of them for search."""
    if not cluster_ids:
        return
    ids = sorted(cluster_ids)
    await conn.execute(
        """WITH members AS (
             SELECT cluster_id, count(*) AS n, (array_agg(id ORDER BY first_seen_at, id))[1] AS main
             FROM job_posting WHERE cluster_id = ANY(%s) AND status = 'active' GROUP BY cluster_id),
           upd AS (
             UPDATE dedup_cluster c SET member_count = m.n, canonical_job_id = m.main, updated_at = now()
             FROM members m WHERE c.id = m.cluster_id)
           UPDATE job_posting j SET is_canonical = (j.id = m.main)
           FROM members m WHERE j.cluster_id = m.cluster_id AND j.is_canonical IS DISTINCT FROM (j.id = m.main)""",
        (ids,),
    )
    await conn.execute(
        """DELETE FROM dedup_cluster c WHERE c.id = ANY(%s)
             AND NOT EXISTS (SELECT 1 FROM job_posting j WHERE j.cluster_id = c.id AND j.status = 'active')""",
        (ids,),
    )
    await enqueue(conn, ids)


async def enqueue(conn: AsyncConnection, cluster_ids: list[int]) -> None:
    """The search index is keyed by group. Whether that means add or delete is decided when the queue is drained."""
    await conn.execute(
        "INSERT INTO search_outbox (index_name, entity_id, op) SELECT 'jobs', unnest(%s::bigint[]), 'upsert'", (cluster_ids,)
    )


async def refresh_counts(conn: AsyncConnection, target_id: int, company_id: int) -> None:
    await conn.execute(
        """UPDATE crawl_target SET active_job_count =
             (SELECT count(*) FROM job_posting WHERE target_id = %(t)s AND status = 'active') WHERE id = %(t)s""",
        {"t": target_id},
    )
    await conn.execute(
        """UPDATE company SET active_job_count =
             (SELECT count(*) FROM job_posting WHERE company_id = %(c)s AND status = 'active') WHERE id = %(c)s""",
        {"c": company_id},
    )


async def record_failures(conn: AsyncConnection, target_id: int, listing: Listing, run_id: int) -> None:
    for f in listing.failures[:100]:
        await conn.execute(
            """INSERT INTO ingest_error (target_id, stage, external_id, error_class, message, crawl_run_id)
               VALUES (%s, 'parse', %s, %s, %s, %s)
               ON CONFLICT (target_id, stage, external_id, error_class) DO UPDATE SET
                 occurrences = ingest_error.occurrences + 1, last_seen_at = now(), message = EXCLUDED.message""",
            (target_id, f.external_id, f.message.split(":")[0], f.message, run_id),
        )


async def _event(conn: AsyncConnection, job_id: int, event: str, run_id: int | None) -> None:
    await conn.execute(
        "INSERT INTO job_event (job_id, event, crawl_run_id) VALUES (%s, %s, %s)",
        (job_id, event, run_id),
    )


async def load_target(conn: AsyncConnection, target_id: int) -> dict[str, Any]:
    cur = await conn.execute(
        f"""SELECT {TARGET_COLUMNS} FROM crawl_target t JOIN source s ON s.id = t.source_id
            LEFT JOIN company c ON c.id = t.company_id WHERE t.id = %s""",
        (target_id,),
    )
    return await cur.fetchone()


async def take_down(conn: AsyncConnection, target_id: int, status: str, reason: str) -> int:
    """Stops checking a board and removes its jobs from the site."""
    target = await load_target(conn, target_id)
    rows = await (await conn.execute(
        "SELECT id FROM job_posting WHERE target_id = %s AND status IN ('active', 'hidden')", (target_id,)
    )).fetchall()  # fmt: skip
    await refresh_clusters(conn, await expire(conn, [r["id"] for r in rows], "source_gone", None))
    await refresh_counts(conn, target_id, target["company_id"])
    await conn.execute(
        """UPDATE crawl_target SET status = %s, status_reason = %s, http_etag = NULL, http_last_modified = NULL,
             listing_hash = NULL WHERE id = %s""", (status, reason, target_id)
    )  # fmt: skip
    return len(rows)
