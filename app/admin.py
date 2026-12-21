"""The numbers behind the owner's Admin tab. Only reads.

There is no single "last crawl": every board has its own clock, so boards are checked around the clock. The tab shows the
latest check, the next one, and how many boards were checked within their interval.
"""

from datetime import UTC, datetime, timedelta
from itertools import count

from app.catalog.schedule import CURRENT_INTERVAL
from app.ingestion.crawl import GONE_AFTER

FINE = ("success", "not_modified", "partial")
DAYS, PROBLEMS = 14, 20  # days in the chart, boards listed one by one
OVERDUE, LATE = timedelta(minutes=10), timedelta(hours=1)
IS_FINE = "IN ('success', 'not_modified', 'partial')"
# A run that really asked the site something. The log also has runs that were cut short when the crawler was restarted, and
# runs that sent nothing because the site is being left alone for a while.
REAL = """(r.outcome IS NOT NULL AND r.error_code IS DISTINCT FROM 'interrupted'
           AND NOT (r.outcome = 'rate_limited' AND r.http_status IS NULL))"""

FAILURES = {
    "rate_limited": "It asked us to slow down (429).",
    "network_error": "The connection broke off.",
    "timeout": "No answer in time.",
    "parse_error": "The answer couldn't be read. The system may have changed its format.",
    "blocked": "It refuses our crawler.",
    "robots_disallowed": "Its robots.txt doesn't allow it.",
    "gone": "It isn't there any more (404).",
}
REASONS = {
    "robots": "Not allowed by robots.txt",
    "the job pages return 404": "Job pages don't open (404), checked once a week",
    "no jobs yet": "No jobs yet, checked once a week",
}


def span(length: timedelta) -> str:
    """'12 seconds', '5 minutes', '2 hours'"""
    seconds = max(1, int(length.total_seconds()))
    for size, unit in ((86_400, "day"), (3600, "hour"), (60, "minute"), (1, "second")):
        if seconds >= size:
            n = seconds // size
            return f"{n:,} {unit}{'s' if n > 1 else ''}"
    raise AssertionError("unreachable")


def scale(top: int) -> list[int]:
    """Round steps for the axis of a chart, from 0 to at least `top`."""
    step = next(s * 10**k for k in count() for s in (1, 2, 5) if top <= 4 * s * 10**k)
    return [step * i for i in range(max(1, -(-top // step)) + 1)]


def state(*, boards: int, overdue: int, late: int, last_started: datetime | None, now: datetime) -> str:
    """Quiet times are normal, so silence alone means nothing. It's a problem only if boards are waiting."""
    if not boards:
        return "empty"
    if overdue and (last_started is None or now - last_started > OVERDUE):
        return "stopped"
    return "behind" if late else "running"


def failure(outcome: str, http_status: int | None) -> str:
    if outcome == "http_error":
        return f"The server answered with an error{f' ({http_status})' if http_status else ''}."
    return FAILURES.get(outcome, "The check failed.")


async def crawler(conn) -> dict:
    async def rows(sql: str, *params) -> list[dict]:
        return await (await conn.execute(sql, params)).fetchall()

    now = datetime.now(UTC)
    sources = await rows(
        f"""WITH runs AS (
              SELECT x.source_id, count(*) AS checks, count(*) FILTER (WHERE NOT r.outcome {IS_FINE}) AS failed
              FROM crawl_run r JOIN crawl_target x ON x.id = r.target_id
              WHERE r.started_at > now() - interval '1 day' AND {REAL} GROUP BY 1)
            SELECT s.name, s.enabled, sum(t.active_job_count)::int AS jobs, count(*) FILTER (WHERE own) AS boards,
              count(*) FILTER (WHERE own AND t.last_success_at > now() - t.min_interval) AS checked,
              count(*) FILTER (WHERE own AND NOT t.last_outcome {IS_FINE}) AS failing,
              count(*) FILTER (WHERE own AND t.next_crawl_at < now() - %s) AS overdue,
              count(*) FILTER (WHERE own AND t.next_crawl_at < now() - %s) AS late,
              max(t.last_attempt_at) FILTER (WHERE own) AS last_started,
              max(t.last_success_at) FILTER (WHERE own) AS last_ok,
              min(t.next_crawl_at) FILTER (WHERE own AND t.lease_owner IS NULL) AS next,
              max(t.next_crawl_at) FILTER (WHERE own AND t.consecutive_failures = 0) AS all_by,
              COALESCE(max(runs.checks), 0) AS checks, COALESCE(max(runs.failed), 0) AS failed
            FROM crawl_target t JOIN source s ON s.id = t.source_id LEFT JOIN runs ON runs.source_id = s.id,
              LATERAL (SELECT t.feed_id IS NULL AS own) o
            WHERE t.status = 'active' GROUP BY s.id ORDER BY jobs DESC, s.name""",
        OVERDUE, LATE,
    )  # fmt: skip
    for s in sources:  # a few missing boards are normal; a feed is one board, so it counts at once
        s["status"] = "off" if not s["enabled"] else "retrying" if s["failing"] * 20 >= s["boards"] > 0 else "ok"
    on = [s for s in sources if s["enabled"]]
    total = {k: sum(s[k] for s in on) for k in ("boards", "checked", "overdue", "late", "checks", "failed", "failing")}
    started = max((s["last_started"] for s in on if s["last_started"]), default=None)
    upcoming = min((s for s in on if s["next"]), key=lambda s: s["next"], default=None)

    last = await rows(
        f"""SELECT s.name AS source, r.finished_at AS at, r.outcome::text, r.http_status, r.jobs_new, r.jobs_updated, r.jobs_expired
            FROM crawl_run r JOIN crawl_target t ON t.id = r.target_id JOIN source s ON s.id = t.source_id
            WHERE {REAL} ORDER BY r.started_at DESC LIMIT 1"""
    )  # fmt: skip
    for r in last:
        words = {"jobs_new": "new", "jobs_updated": "updated", "jobs_expired": "closed"}
        changes = [f"{r[k]:,} {word}" for k, word in words.items() if r[k]]
        r["what"] = ", ".join(changes) or "nothing new" if r["outcome"] in FINE else failure(r["outcome"], r["http_status"])

    every = (await rows(f"SELECT {CURRENT_INTERVAL} AS t"))[0]["t"]
    problems, days = await _problems(rows), await _days(rows) if last else []
    return {
        "now": now, "every": span(every), "sources": sources, "last": last[0] if last else None, "last_started": started,
        "next": upcoming and {"source": upcoming["name"], "at": upcoming["next"]},
        "all_by": max((s["all_by"] for s in on if s["all_by"]), default=None),
        "state": state(now=now, last_started=started, **{k: total[k] for k in ("boards", "overdue", "late")}),
        "retrying": sum(s["status"] == "retrying" for s in on), "problems": problems,
        "attention": problems[0]["total"] if problems else 0,
        "off": await _switched_off(rows), "days": days, "peak": max((max(d["new"], d["closed"]) for d in days), default=0), **total,
    }  # fmt: skip


async def _problems(rows) -> list[dict]:
    """Boards whose last check failed. While a site is being left alone, its boards all wait for the same reason, so they
    aren't listed one by one; the source shows it. A feed is listed, with the failure that made it wait."""
    found = await rows(
        f"""SELECT c.name AS company, c.slug, s.name AS source, t.last_success_at, t.next_crawl_at, t.consecutive_failures AS tries,
              COALESCE(f.outcome, t.last_outcome)::text AS outcome, f.http_status,
              (SELECT count(*) FROM job_posting j WHERE j.target_id = t.id AND j.status = 'hidden') AS hidden, count(*) OVER () AS total
            FROM crawl_target t JOIN source s ON s.id = t.source_id LEFT JOIN company c ON c.id = t.company_id
            LEFT JOIN LATERAL (SELECT r.outcome, r.http_status FROM crawl_run r
              WHERE r.target_id = t.id AND {REAL} AND NOT r.outcome {IS_FINE} ORDER BY r.started_at DESC LIMIT 1) f ON true
            WHERE t.status = 'active' AND t.feed_id IS NULL AND s.enabled AND NOT t.last_outcome {IS_FINE}
              AND (t.company_id IS NULL OR t.last_outcome <> 'rate_limited')
            ORDER BY t.company_id IS NOT NULL, t.consecutive_failures DESC, t.id LIMIT %s""",
        PROBLEMS,
    )
    for p in found:
        p["name"] = p["company"] or f"The whole {p['source']} feed"
        text = failure(p["outcome"], p["http_status"])
        if p["outcome"] == "gone":
            text = f"The board is gone (404), try {p['tries']} of {GONE_AFTER}."
            if p["tries"] >= GONE_AFTER:
                text = "The board is gone (404), so its jobs are closed. We still try once a day."
        if p["hidden"]:
            text += f" Its {p['hidden']:,} jobs are hidden." if p["hidden"] > 1 else " Its job is hidden."
        p["text"] = text
    return found


async def _switched_off(rows) -> list[dict]:
    """Boards that aren't checked any more. The alarming ones were stopped because a site blocked us or can't be read."""
    found = await rows(
        """SELECT status = 'quarantined' AS alarming, COALESCE(status_reason, status::text) AS reason, count(*) AS n
           FROM crawl_target WHERE status <> 'active' GROUP BY 1, 2 ORDER BY 1 DESC, 3 DESC, 2"""
    )
    for r in found:
        reason = REASONS.get(r["reason"], r["reason"][:1].upper() + r["reason"][1:])
        r["reason"] = f"Blocked or unreadable: {reason}" if r["alarming"] else reason
    return [{k: r[k] for k in ("reason", "n", "alarming")} for r in found]


async def _days(rows) -> list[dict]:
    """New and closed jobs per day, from the first day with something to count. A board's first day is left out: all its jobs
    look new then, and the closed ones would look like a loss."""
    return await rows(
        """WITH d AS (SELECT (now() AT TIME ZONE 'UTC')::date AS today),
             per_day AS (
               SELECT (r.started_at AT TIME ZONE 'UTC')::date AS day, sum(r.jobs_new) AS new, sum(r.jobs_expired) AS closed
               FROM crawl_run r JOIN crawl_target t ON t.id = r.target_id
               WHERE r.started_at >= (SELECT today FROM d) - %s::int AND (r.jobs_new > 0 OR r.jobs_expired > 0)
                 AND r.started_at > t.created_at + interval '1 day' GROUP BY 1)
           SELECT g::date AS day, COALESCE(p.new, 0)::int AS new, COALESCE(p.closed, 0)::int AS closed
           FROM d, generate_series((SELECT min(day) FROM per_day), d.today, interval '1 day') g
           LEFT JOIN per_day p ON p.day = g::date ORDER BY 1""",
        DAYS - 1,
    )


async def people(conn) -> list[tuple[str, int]]:
    """Totals only. Who they are, and what they save or search, stays out of the Admin tab."""
    r = await (await conn.execute(
        """SELECT (SELECT count(*) FROM app_user) AS accounts,
             (SELECT count(*) FROM app_user WHERE last_login_at > now() - interval '7 days') AS week,
             count(*) FILTER (WHERE state = 'saved') AS saved, count(*) FILTER (WHERE state = 'applied') AS applied,
             (SELECT count(*) FROM saved_search) AS searches,
             (SELECT count(*) FROM saved_search WHERE alert_at IS NOT NULL) AS alerts FROM user_job"""
    )).fetchone()  # fmt: skip
    return [("Accounts", r["accounts"]), ("Signed in during the last 7 days", r["week"]), ("Saved jobs", r["saved"]),
            ("Marked as applied", r["applied"]), ("Saved searches", r["searches"]), ("With a daily alert", r["alerts"])]  # fmt: skip
