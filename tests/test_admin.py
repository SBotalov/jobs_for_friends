"""The owner's Admin tab: who may open it, and whether its numbers say what really happened."""

import re
from datetime import UTC, datetime, timedelta

import pytest

from app import admin
from app.core.config import settings
from tests.test_access import outside, sign_in  # noqa: F401
from tests.test_accounts import ANNA, enter, visitor  # noqa: F401
from tests.test_web import site  # noqa: F401

PAGES = ("/admin", "/admin/visitors", "/stats")
NOW = datetime(2026, 12, 17, 12, tzinfo=UTC)
TAB = 'href="/admin"'


def words(html: str) -> str:
    return " ".join(re.sub(r"<[^>]+>", " ", html).split())


async def run(pool, target, ago="1 hour", outcome="success", **values):
    """One line in the crawl log, `ago` before now."""
    row = {"outcome": outcome, "requests": 1, "http_status": 200 if outcome in admin.FINE else None} | values
    async with pool.connection() as conn:
        await conn.execute(
            f"""INSERT INTO crawl_run (target_id, started_at, finished_at, {", ".join(row)})
                VALUES (%s, now() - %s::interval, now() - %s::interval, {", ".join(["%s"] * len(row))})""",
            (target, ago, ago, *row.values()),
        )


async def change(pool, sql, *params):
    async with pool.connection() as conn:
        await conn.execute(sql, params)


async def overview(pool):
    async with pool.connection() as conn:
        return await admin.crawler(conn)


# --- who may open it ---------------------------------------------------------------------------------


@pytest.mark.parametrize("path", PAGES)
async def test_a_stranger_is_sent_to_the_login_page(outside, path):  # noqa: F811
    assert (await outside.get(path)).headers["location"].startswith("/login")


@pytest.mark.parametrize("wanted", ["", " ", "78", "None", "7", "777"])
async def test_signing_in_is_not_enough(visitor, monkeypatch, wanted):  # noqa: F811
    monkeypatch.setattr(settings(), "admin_telegram_id", wanted)
    await enter(visitor)
    for path in PAGES:
        r = await visitor.get(path)
        assert r.status_code == 404 and "Crawler" not in r.text
    assert TAB not in (await visitor.get("/jobs")).text


async def test_the_shared_password_is_not_enough(outside, monkeypatch):  # noqa: F811
    monkeypatch.setattr(settings(), "admin_telegram_id", str(ANNA["id"]))
    await sign_in(outside)
    assert [(await outside.get(p)).status_code for p in PAGES] == [404] * 3
    assert TAB not in (await outside.get("/jobs")).text


async def test_the_owner_opens_it_with_telegram(visitor, monkeypatch):  # noqa: F811
    monkeypatch.setattr(settings(), "admin_telegram_id", str(ANNA["id"]))
    await enter(visitor)
    assert TAB in (await visitor.get("/jobs")).text
    for path in PAGES[:2]:
        r = await visitor.get(path)
        assert r.status_code == 200 and r.headers["cache-control"] == "no-store"
    await visitor.post("/logout")
    assert (await visitor.get("/admin")).status_code == 303


async def test_the_owner_opens_it_through_the_tunnel(site):  # noqa: F811
    assert TAB in (await site.get("/jobs")).text
    assert [(await site.get(p)).status_code for p in PAGES[:2]] == [200, 200]
    assert (await site.get("/stats")).headers["location"] == "/admin/visitors"


# --- is the crawler working? -------------------------------------------------------------------------


@pytest.mark.parametrize("overdue, late, last, state", [
    (0, 0, 5, "running"),
    (0, 0, 300, "running"),  # a quiet hour: nothing was due
    (9, 0, 1, "running"),  # a queue, and it is being worked off
    (9, 4, 1, "behind"),
    (9, 0, 11, "stopped"),
    (9, 9, 600, "stopped"),
    (9, 0, None, "stopped"),
])  # fmt: skip
def test_state(overdue, late, last, state):
    started = None if last is None else NOW - timedelta(minutes=last)
    assert admin.state(boards=10, overdue=overdue, late=late, last_started=started, now=NOW) == state


def test_state_without_boards():
    assert admin.state(boards=0, overdue=0, late=0, last_started=None, now=NOW) == "empty"


@pytest.mark.parametrize("seconds, text", [(0, "1 second"), (1, "1 second"), (59, "59 seconds"), (60, "1 minute"), (3599, "59 minutes"),
                                           (3600, "1 hour"), (9000, "2 hours"), (172_800, "2 days")])  # fmt: skip
def test_span(seconds, text):
    assert admin.span(timedelta(seconds=seconds)) == text


# --- the crawler's numbers ---------------------------------------------------------------------------


async def test_last_and_next_check(pool, board):
    await change(pool, """UPDATE crawl_target SET last_attempt_at = now() - interval '90 seconds', last_outcome = 'success',
                            last_success_at = now() - interval '89 seconds', next_crawl_at = now() + interval '5 hours'""")  # fmt: skip
    await run(pool, board, "2 hours", jobs_new=5)
    await run(pool, board, "90 seconds", jobs_new=2, jobs_expired=1)
    o = await overview(pool)
    assert o["state"] == "running" and o["last"]["source"] == "Greenhouse" and o["last"]["what"] == "2 new, 1 closed"
    assert 80 < (datetime.now(UTC) - o["last"]["at"]).total_seconds() < 120
    assert 4.9 < (o["next"]["at"] - datetime.now(UTC)).total_seconds() / 3600 < 5.1
    assert (o["checked"], o["boards"]) == (1, 1) and o["sources"][0]["status"] == "ok"


async def test_a_board_that_was_not_checked_in_time_does_not_count_as_checked(pool, board):
    await change(pool, "UPDATE crawl_target SET last_success_at = now() - min_interval - interval '1 minute'")
    assert (await overview(pool))["checked"] == 0


async def test_paused_boards_and_switched_off_sources_are_never_overdue(pool, board):
    await change(
        pool, "UPDATE crawl_target SET next_crawl_at = now() - interval '2 hours', last_attempt_at = now() - interval '8 hours'"
    )
    assert (await overview(pool))["state"] == "stopped"
    await change(pool, "UPDATE source SET enabled = false")
    o = await overview(pool)
    assert o["state"] == "empty" and o["sources"][0]["status"] == "off"
    await change(pool, "UPDATE source SET enabled = true")
    await change(pool, "UPDATE crawl_target SET status = 'paused', status_reason = 'no jobs on first check'")
    o = await overview(pool)
    assert o["state"] == "empty" and o["off"] == [{"reason": "No jobs on first check", "n": 1, "alarming": False}]


async def test_what_the_page_says_when_something_is_wrong(pool, board, site):  # noqa: F811
    async def says(next_check, last_check):
        await change(pool, "UPDATE crawl_target SET next_crawl_at = now() - %s::interval, last_attempt_at = now() - %s::interval",
                     next_check, last_check)  # fmt: skip
        return words((await site.get("/admin")).text)

    assert "Stopped. 1 board is overdue, and no check has started for 3 hours." in await says("2 hours", "3 hours")
    assert "Stopped. 1 board is overdue, and no check has ever started." in await says("2 hours", None)
    assert "Running, but behind. 1 board is more than an hour late." in await says("2 hours", "1 minute")
    assert "Running normally." in await says("1 minute", "3 hours")


async def test_only_real_failures_count(pool, board):
    await run(pool, board, outcome="not_modified")
    await run(pool, board, outcome="network_error", error_code="network_error")
    await run(pool, board, outcome="network_error", error_code="interrupted", requests=0)  # the crawler was restarted
    await run(pool, board, outcome="rate_limited", error_code="rate_limited", requests=0)  # it waits, nothing was sent
    await run(pool, board, "25 hours", outcome="timeout")
    o = await overview(pool)
    assert (o["failed"], o["checks"]) == (1, 2) and o["sources"][0]["failed"] == 1
    await run(pool, board, outcome="rate_limited", http_status=429)  # the site did ask us to slow down
    assert (await overview(pool))["failed"] == 2


async def test_a_board_that_is_gone_needs_attention(pool, board, site):  # noqa: F811
    await change(pool, "UPDATE company SET name = 'A<b>cme'")
    await change(pool, "UPDATE job_posting SET status = 'hidden', status_reason = 'unverified' WHERE external_id IN ('1', '2')")
    await change(pool, """UPDATE crawl_target SET last_outcome = 'gone', consecutive_failures = 2,
                            next_crawl_at = now() + interval '20 hours'""")  # fmt: skip
    await run(pool, board, outcome="gone", http_status=404)
    o = await overview(pool)
    [item] = o["problems"]
    assert item["name"] == "A<b>cme" and item["text"] == "The board is gone (404), try 2 of 3. Its 2 jobs are hidden."
    assert o["sources"][0]["status"] == "retrying"
    page = (await site.get("/admin")).text
    assert "A&lt;b&gt;cme" in page and "A<b>cme" not in page and "try 2 of 3" in page


async def test_a_waiting_feed_shows_why_it_waits(pool, board):
    """After a broken download the crawler leaves the feed alone for an hour. The log then only says that it waits."""
    await change(pool, "UPDATE crawl_target SET company_id = NULL, last_outcome = 'rate_limited', consecutive_failures = 3")
    await run(pool, board, "2 hours", outcome="rate_limited", http_status=429)
    await run(pool, board, "50 minutes", outcome="network_error", error_code="network_error")
    await run(pool, board, "20 minutes", outcome="rate_limited", error_code="rate_limited", requests=0)
    [item] = (await overview(pool))["problems"]
    assert item["name"] == "The whole Greenhouse feed" and item["text"] == "The connection broke off."


async def test_boards_that_only_wait_for_their_site_are_not_listed_one_by_one(pool, board):
    await change(pool, "UPDATE crawl_target SET last_outcome = 'rate_limited', consecutive_failures = 1")
    o = await overview(pool)
    assert o["problems"] == [] and o["sources"][0]["status"] == "retrying"


async def test_a_boards_first_day_is_not_counted(pool, board):
    """All its jobs look new then. Without this, adding companies looks like a flood of new jobs."""
    await change(pool, "UPDATE crawl_target SET created_at = now() - interval '4 days'")
    await run(pool, board, "95 hours", jobs_new=500, jobs_expired=9)
    assert (await overview(pool))["days"] == []
    await run(pool, board, "2 days", jobs_new=4)
    await run(pool, board, "1 second", jobs_new=3, jobs_expired=2)
    days = (await overview(pool))["days"]
    assert [(d["new"], d["closed"]) for d in days] == [(4, 0), (0, 0), (3, 2)]  # it starts where counting starts, without gaps


async def test_blocked_boards_stand_out(pool, board):
    await change(pool, "UPDATE crawl_target SET status = 'quarantined', status_reason = 'HTTP 403'")
    assert (await overview(pool))["off"] == [{"reason": "Blocked or unreadable: HTTP 403", "n": 1, "alarming": True}]


async def test_the_page_works_before_the_first_check(pool, board, site):  # noqa: F811
    await change(pool, "DELETE FROM job_posting")
    await change(pool, "UPDATE crawl_target SET last_success_at = NULL, last_attempt_at = NULL")
    page = words((await site.get("/admin")).text)
    assert "No check yet" in page and "Every board answered" in page


# --- visitors ----------------------------------------------------------------------------------------


async def test_visitors_and_people(visitor, monkeypatch):  # noqa: F811
    monkeypatch.setattr(settings(), "admin_telegram_id", str(ANNA["id"]))
    await enter(visitor)
    async with visitor.pool.connection() as conn:
        await conn.execute(
            "INSERT INTO traffic_visitor SELECT current_date - 1, decode(md5(i::text), 'hex'), 4 FROM generate_series(1, 3) i"
        )
        await conn.execute("INSERT INTO traffic_count VALUES (current_date, 'search', 'nurse', 7)")
    page = words((await visitor.get("/admin/visitors")).text)
    assert "Visitors today 0 Yesterday: 3" in page and "Pages today 0 Yesterday: 12" in page
    assert "Searches today 7 Yesterday: 0" in page and "nurse 7" in page
    assert "Accounts 1" in page and "Saved searches 0" in page


async def test_opening_the_admin_tab_is_not_a_visit(visitor, monkeypatch):  # noqa: F811
    from tests.test_access import counts

    monkeypatch.setattr(settings(), "admin_telegram_id", str(ANNA["id"]))
    await enter(visitor)
    for path in PAGES[:2]:
        await visitor.get(path)
    assert (await counts(visitor.pool))[0]["pages"] == 0
