"""What happens to stored jobs when a board changes. These are the rules that keep wrong jobs off the site."""

from datetime import UTC, datetime, timedelta

import httpx
import pytest

from app.ingestion import crawl as C
from app.ingestion import snapshots as saved
from app.ingestion.housekeeping import hide_unverified, wake_resting_boards
from app.ingestion.http import PoliteClient
from app.ingestion.reconcile import apply_listing
from app.search.documents import build
from tests.conftest import RATES, job, listing


async def apply(pool, board, items, run=1, **kw):
    async with pool.connection() as conn:
        return await apply_listing(conn, await C.load_target(conn, board), items, RATES, run, **kw)


async def rows(pool, sql, *params):
    async with pool.connection() as conn:
        return await (await conn.execute(sql, params)).fetchall()


async def statuses(pool):
    return {r["external_id"]: r["status"] for r in await rows(pool, "SELECT external_id, status::text FROM job_posting")}


async def test_same_list_twice_changes_nothing(pool, board):
    first = await apply(pool, board, listing(job("1"), job("2", "Designer")))
    again = await apply(pool, board, listing(job("1"), job("2", "Designer")))
    assert (first.new, again.new, again.updated, again.expired) == (2, 0, 0, 0)
    assert len(await rows(pool, "SELECT 1 FROM job_event")) == 2


async def test_changed_job_is_updated_and_keeps_its_id(pool, board):
    await apply(pool, board, listing(job("1")))
    before = await rows(pool, "SELECT id FROM job_posting")
    ch = await apply(pool, board, listing(job("1", "Senior Backend Engineer", "Munich, Germany")))
    after = await rows(pool, "SELECT id, seniority::text FROM job_posting")
    assert ch.updated == 1 and after[0]["id"] == before[0]["id"] and after[0]["seniority"] == "senior"
    assert len(await rows(pool, "SELECT 1 FROM job_posting_location")) == 1
    assert len(await rows(pool, "SELECT 1 FROM dedup_cluster")) == 1  # the old group is gone


async def test_closed_job_expires_and_can_come_back(pool, board):
    await apply(pool, board, listing(job("1"), job("2", "Designer")))
    assert (await apply(pool, board, listing(job("1")))).expired == 1
    assert await statuses(pool) == {"1": "active", "2": "expired"}
    await apply(pool, board, listing(job("1"), job("2", "Designer")))
    assert await statuses(pool) == {"1": "active", "2": "active"}
    assert [r["event"] for r in await rows(pool, "SELECT event FROM job_event ORDER BY id")][-1] == "reactivated"


async def test_incomplete_list_never_expires_a_job(pool, board):
    await apply(pool, board, listing(job("1"), job("2", "Designer")))
    assert (await apply(pool, board, listing(job("3", "Nurse"), complete=False))).expired == 0
    assert set((await statuses(pool)).values()) == {"active"}


async def test_mass_drop_waits_for_a_second_look(pool, board):
    many = [job(str(i), f"Role {i}") for i in range(30)]
    await apply(pool, board, listing(*many))
    held = await apply(pool, board, listing(many[0]))
    assert held.guard_tripped and held.expired == 0
    assert (await apply(pool, board, listing(many[0]), confirmed=True)).expired == 29


async def test_same_role_in_several_cities_is_one_card(pool, board):
    ch = await apply(pool, board, listing(job("1", place="Berlin, Germany"), job("2", "Backend Engineer - Munich", "Munich, Germany"),
                                          job("3", "Designer", "Paris, France")))  # fmt: skip
    async with pool.connection() as conn:
        docs = {d["title"]: d for d in await build(conn, list(ch.clusters))}
    card = docs["Backend Engineer"]
    assert len(docs) == 2 and card["openings"] == 2
    assert {p["url"] for p in card["postings"]} == {"https://example.com/jobs/1", "https://example.com/jobs/2"}
    assert card["countries"] == ["DE"] and card["locations"] == ["Berlin, Germany", "Munich, Germany"]


async def test_card_survives_until_its_last_posting_closes(pool, board):
    await apply(pool, board, listing(job("1"), job("2", place="Munich, Germany")))
    ch = await apply(pool, board, listing(job("2", place="Munich, Germany")))
    async with pool.connection() as conn:
        docs = await build(conn, list(ch.clusters))
    assert docs[0]["openings"] == 1 and docs[0]["locations"] == ["Munich, Germany"]
    ch = await apply(pool, board, listing())
    assert ch.expired == 1 and not await rows(pool, "SELECT 1 FROM dedup_cluster")


async def test_undated_jobs_are_not_called_new(pool, board):
    def undated(ext, title):
        return job(ext, title).model_copy(update={"posted_at": None})

    await apply(pool, board, listing(undated("1", "Nurse"), job("2", "Designer")))
    ch = await apply(pool, board, listing(undated("1", "Nurse"), job("2", "Designer"), undated("3", "Driver")))
    ids = [r["id"] for r in await rows(pool, "SELECT id FROM dedup_cluster")]
    async with pool.connection() as conn:
        kinds = {d["title"]: d["date_kind"] for d in await build(conn, ids)}
    assert ch.new == 1 and kinds == {"Nurse": "unknown", "Designer": "posted", "Driver": "found"}


async def test_jobs_of_an_unchecked_board_are_hidden_then_shown_again(pool, board):
    await apply(pool, board, listing(job("1")))
    async with pool.connection() as conn:
        await conn.execute("UPDATE crawl_target SET last_success_at = now() - interval '23 hours'")
        assert await hide_unverified(conn) == 1
    assert await statuses(pool) == {"1": "hidden"} and not await rows(pool, "SELECT 1 FROM dedup_cluster")
    async with pool.connection() as conn:
        assert await C.set_hidden(conn, [board], False) == 1
    cluster = await rows(pool, "SELECT member_count FROM dedup_cluster")
    assert await statuses(pool) == {"1": "active"} and cluster[0]["member_count"] == 1


POSTED = datetime(2026, 12, 1, tzinfo=UTC)  # the date that job() gives


async def refreshed(pool):
    return {r["external_id"]: r["refreshed_at"] for r in await rows(pool, "SELECT external_id, refreshed_at FROM job_posting")}


async def test_an_update_is_noted_although_no_fact_changed(pool, board):
    await apply(pool, board, listing(job("1"), job("2", "Nurse", source_updated_at=POSTED + timedelta(hours=3))))
    assert await refreshed(pool) == {"1": None, "2": None}  # edits on the day it was posted say nothing
    await rows(pool, "DELETE FROM search_outbox RETURNING id")
    later = POSTED + timedelta(days=6)
    ch = await apply(pool, board, listing(job("1", source_updated_at=later), job("2", "Nurse")))
    assert ch.updated == 0 and await refreshed(pool) == {"1": later, "2": None}
    queued = await rows(pool, "SELECT entity_id FROM search_outbox")
    ids = [r["id"] for r in await rows(pool, "SELECT id FROM dedup_cluster ORDER BY id")]
    assert [r["entity_id"] for r in queued] == ids[:1]
    async with pool.connection() as conn:
        docs = {d["title"]: d for d in await build(conn, ids)}
    assert docs["Backend Engineer"]["fresh_at"] == docs["Backend Engineer"]["updated_at"] == later.timestamp()
    assert docs["Backend Engineer"]["listed_at"] == docs["Nurse"]["fresh_at"] == POSTED.timestamp()
    assert docs["Nurse"]["updated_at"] == 0


async def test_a_job_that_comes_back_counts_as_updated(pool, board):
    both = listing(job("1"), job("2", "Nurse"))
    await apply(pool, board, both)
    for gone, counts in (("5 hours", False), ("25 hours", True)):
        assert (await apply(pool, board, listing(job("1")))).expired == 1
        await rows(pool, f"UPDATE job_posting SET expired_at = now() - interval '{gone}' WHERE external_id = '2' RETURNING id")
        ch = await apply(pool, board, both)
        dates = await refreshed(pool)
        assert dates["1"] is None and bool(dates["2"]) == counts
    assert datetime.now(UTC) - dates["2"] < timedelta(minutes=1)
    async with pool.connection() as conn:
        [doc] = await build(conn, list(ch.clusters))
    assert doc["title"] == "Nurse" and doc["fresh_at"] == doc["updated_at"] == int(dates["2"].timestamp())
    assert doc["listed_at"] == POSTED.timestamp()


async def test_an_unknown_job_with_an_old_date_counts_as_updated(pool, board):
    async def checked(when, outcome="success"):
        await rows(pool, "UPDATE crawl_target SET last_success_at = %s, last_outcome = %s RETURNING id", when, outcome)

    await apply(pool, board, listing(job("1")))  # the first look: all of it was there before
    await checked(POSTED + timedelta(hours=5))
    await apply(pool, board, listing(job("2", "Nurse"), complete=False))  # posted about when we last looked
    await checked(POSTED + timedelta(days=9), "partial")
    await apply(pool, board, listing(job("3", "Driver"), complete=False))  # perhaps it was in the part we couldn't read
    assert set((await refreshed(pool)).values()) == {None}
    await checked(POSTED + timedelta(days=9))
    await apply(pool, board, listing(job("4", "Cook"), job("5", "Baker").model_copy(update={"posted_at": None}), complete=False))
    dates = await refreshed(pool)
    assert dates.pop("4") and set(dates.values()) == {None}


async def test_a_whole_board_that_returns_is_not_news(pool, board):
    many = listing(*(job(str(i), f"Role {i}") for i in range(30)))
    await apply(pool, board, many)
    assert (await apply(pool, board, listing(), confirmed=True)).expired == 30
    await rows(pool, "UPDATE job_posting SET expired_at = now() - interval '2 days' RETURNING id")
    await apply(pool, board, many)
    assert set((await statuses(pool)).values()) == {"active"} and set((await refreshed(pool)).values()) == {None}


async def test_a_mass_update_is_not_news(pool, board):
    alone, mass = POSTED + timedelta(days=3), POSTED + timedelta(days=8)

    def jobs(when):  # each job a few seconds after the one before
        return [job(str(i), f"Role {i}", source_updated_at=when + timedelta(seconds=4 * i)) for i in range(10)]

    await apply(pool, board, listing(*(j.model_copy(update={"source_updated_at": alone}) if j.external_id == "0" else
                                       j.model_copy(update={"source_updated_at": None}) for j in jobs(alone))))  # fmt: skip
    await apply(pool, board, listing(*jobs(mass)))
    dates = await refreshed(pool)
    assert dates.pop("0") == alone and set(dates.values()) == {None}  # what we knew before stays
    await apply(pool, board, listing(*jobs(mass)[:9]))  # nine at once is not a mass update
    dates = await refreshed(pool)
    assert dates.pop("9") is None and all(when >= mass for when in dates.values())


# --- whole runs against a fake site --------------------------------------------------------------------


class Site:
    def __init__(self, **pages):
        self.pages, self.seen, self.slept = pages, [], []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.seen.append(request)
        page = self.pages.get(request.url.path, httpx.Response(404))
        return page(request) if callable(page) else page

    async def sleep(self, seconds):
        self.slept.append(seconds)


BOARD = "/v1/boards/acme/jobs"


def greenhouse(*jobs):
    return {"jobs": [{"id": i, "title": t, "absolute_url": f"https://example.com/jobs/{i}", "company_name": "Acme GmbH",
                      "location": {"name": "Berlin, Germany"}, "first_published": "2026-12-01T10:00:00Z"} for i, t in jobs],
            "meta": {"total": len(jobs)}}  # fmt: skip


async def run(pool, board, site):
    client = PoliteClient(pool, httpx.MockTransport(site), sleep=site.sleep)
    async with pool.connection() as conn:
        target = await C.load_target(conn, board)
    outcome = await C.crawl(pool, client, target, RATES)
    await client.aclose()
    async with pool.connection() as conn:
        return outcome, await (await conn.execute("SELECT * FROM crawl_target WHERE id = %s", (board,))).fetchone()


@pytest.fixture(autouse=True)
def snapshots(tmp_path, monkeypatch):
    monkeypatch.setattr(saved, "SNAPSHOTS", tmp_path)


async def test_first_run_names_the_company_and_second_run_gets_304(pool, board):
    def jobs_page(request):
        if request.headers.get("if-none-match") == '"v1"':
            return httpx.Response(304)
        return httpx.Response(200, json=greenhouse((1, "Nurse")), headers={"etag": '"v1"'})

    site = Site(**{BOARD: jobs_page, "/jobs/1": httpx.Response(200)})
    outcome, target = await run(pool, board, site)
    assert outcome == "success" and target["active_job_count"] == 1
    assert (await rows(pool, "SELECT name, slug FROM company"))[0] == {"name": "Acme GmbH", "slug": "acme-gmbh"}
    assert (await rows(pool, "SELECT attribution FROM job_posting"))[0]["attribution"] == "Acme GmbH careers (via Greenhouse)"
    outcome, target = await run(pool, board, site)
    assert outcome == "not_modified" and target["http_etag"] == '"v1"'
    agents = {r.headers["user-agent"] for r in site.seen}
    assert agents == {"job-aggregator-dev/0.1"}


async def test_an_update_alone_is_noted_in_a_whole_run(pool, board):
    page = greenhouse((1, "Nurse"))
    site = Site(**{BOARD: lambda _: httpx.Response(200, json=page), "/jobs/1": httpx.Response(200)})
    await run(pool, board, site)
    page["jobs"][0]["updated_at"] = "2026-12-07T09:33:22-05:00"
    outcome, _ = await run(pool, board, site)
    assert outcome == "success" and await refreshed(pool) == {"1": datetime(2026, 12, 7, 14, 33, 22, tzinfo=UTC)}
    assert [r["event"] for r in await rows(pool, "SELECT event FROM job_event")] == ["created"]


async def test_robots_txt_is_obeyed(pool, board):
    site = Site(
        **{
            "/robots.txt": httpx.Response(200, text="User-agent: *\nDisallow: /v1/"),
            BOARD: httpx.Response(200, json=greenhouse()),
        }
    )
    outcome, target = await run(pool, board, site)
    assert outcome == "robots_disallowed" and target["status"] == "paused"
    assert [r.url.path for r in site.seen] == ["/robots.txt"]


async def test_unreachable_robots_txt_means_stay_away(pool, board):
    site = Site(**{"/robots.txt": httpx.Response(500), BOARD: httpx.Response(200, json=greenhouse())})
    assert (await run(pool, board, site))[0] == "robots_disallowed"


async def test_requests_to_one_host_are_spaced_out(pool, board):
    site = Site(
        **{
            "/robots.txt": httpx.Response(200, text="User-agent: *\nCrawl-delay: 5"),
            BOARD: httpx.Response(200, json=greenhouse()),
        }
    )
    await run(pool, board, site)
    assert site.slept and max(site.slept) > 4


async def test_429_backs_off_and_keeps_the_jobs(pool, board):
    await apply(pool, board, listing(job("1")))
    site = Site(**{BOARD: httpx.Response(429, headers={"retry-after": "3600"})})
    outcome, target = await run(pool, board, site)
    host = (await rows(pool, "SELECT backoff_until > now() + interval '59 minutes' AS ok FROM crawl_host"))[0]
    assert outcome == "rate_limited" and host["ok"] and target["consecutive_failures"] == 1
    assert await statuses(pool) == {"1": "active"}
    assert (await run(pool, board, site))[0] == "rate_limited"
    assert sum(r.url.path == BOARD for r in site.seen) == 1  # the second run didn't even ask


async def test_server_errors_are_retried_twice(pool, board):
    site = Site(**{BOARD: httpx.Response(502)})
    assert (await run(pool, board, site))[0] == "http_error"
    assert sum(r.url.path == BOARD for r in site.seen) == 3


async def test_changed_format_expires_nothing(pool, board):
    await apply(pool, board, listing(job("1")))
    for _ in range(3):
        outcome, target = await run(pool, board, Site(**{BOARD: httpx.Response(200, json={"data": []})}))
        assert outcome == "parse_error"
    assert target["status"] == "quarantined" and await statuses(pool) == {"1": "active"}


async def test_vanished_board_expires_its_jobs_on_the_third_miss(pool, board):
    await apply(pool, board, listing(job("1")))
    await rows(pool, "UPDATE crawl_target SET last_success_at = now() RETURNING id")
    for expected in ("active", "active", "expired"):
        assert (await run(pool, board, Site()))[0] == "gone"
        assert await statuses(pool) == {"1": expected}


async def test_board_with_dead_job_pages_is_not_listed(pool, board):
    site = Site(**{BOARD: httpx.Response(200, json=greenhouse((1, "Nurse"), (2, "Driver")))})
    outcome, target = await run(pool, board, site)
    assert outcome == "gone" and target["status"] == "paused" and target["status_reason"] == "the job pages return 404"
    assert await statuses(pool) == {}


async def test_greenhouse_jobs_link_to_their_greenhouse_form_when_the_company_pages_are_gone(pool, board):
    site = Site(
        **{BOARD: httpx.Response(200, json=greenhouse((1, "Nurse"), (2, "Driver"))), "/embed/job_app": httpx.Response(200)}
    )
    outcome, target = await run(pool, board, site)
    form = "https://job-boards.greenhouse.io/embed/job_app?for=acme&token={id}"
    assert (outcome, target["status"], target["adapter_config"].get("job_link")) == ("success", "active", form)
    links = {form.replace("{id}", "1"), form.replace("{id}", "2")}
    assert {r["source_url"] for r in await rows(pool, "SELECT source_url FROM job_posting")} == links
    outcome, _ = await run(pool, board, site)  # later checks open no job page and keep the form's links
    assert outcome == "success" and {r["source_url"] for r in await rows(pool, "SELECT source_url FROM job_posting")} == links


async def test_a_board_whose_job_pages_return_404_is_checked_again_a_week_later(pool, board):
    pages = {BOARD: httpx.Response(200, json=greenhouse((1, "Nurse"), (2, "Driver")))}
    outcome, target = await run(pool, board, Site(**pages))
    assert (outcome, target["status"], target["status_reason"]) == ("gone", "paused", C.DEAD_PAGES)
    assert 6.2 < days_to_next_check(target) <= 7
    async with pool.connection() as conn:
        assert await wake_resting_boards(conn) == 0  # the week isn't up
    assert await wake(pool) == 1
    outcome, target = await run(pool, board, Site(**pages))  # still dead: another week
    assert (outcome, target["status"], target["status_reason"]) == ("gone", "paused", C.DEAD_PAGES)
    assert 6.2 < days_to_next_check(target) <= 7
    assert await wake(pool) == 1
    pages["/jobs/1"] = httpx.Response(200)  # the company switched its job pages back on
    outcome, target = await run(pool, board, Site(**pages))
    assert (outcome, target["status"], target["status_reason"]) == ("success", "active", None)
    assert await statuses(pool) == {"1": "active", "2": "active"}


async def test_a_woken_board_is_listed_only_when_one_of_its_job_pages_opens(pool, board):
    def jobs_page(request):
        if request.headers.get("if-none-match") == '"v1"':
            return httpx.Response(304)
        return httpx.Response(200, json=greenhouse((1, "Nurse"), (2, "Driver")), headers={"etag": '"v1"'})

    pages = {BOARD: jobs_page}
    await run(pool, board, Site(**pages))
    # it was once checked without trouble, and kept the list's version: "not modified" mustn't skip a look at the pages
    await rows(pool, """UPDATE crawl_target SET last_success_at = now(), http_etag = '"v1"' RETURNING id""")
    assert await wake(pool) == 1
    outcome, target = await run(pool, board, Site(**pages))  # its job pages are still looked at
    assert (outcome, target["status"], target["status_reason"]) == ("gone", "paused", C.DEAD_PAGES)
    pages["/jobs/1"] = pages["/jobs/2"] = httpx.Response(403)  # a refusal isn't a page that opens
    assert await wake(pool) == 1
    outcome, target = await run(pool, board, Site(**pages))
    assert (outcome, target["status"], target["status_reason"]) == ("gone", "paused", C.DEAD_PAGES)
    assert await statuses(pool) == {}


async def test_an_agency_is_left_out_by_its_real_name(pool, board):
    page = greenhouse((1, "Nurse"))
    page["jobs"][0]["company_name"] = "Acme Staffing"
    site = Site(**{BOARD: httpx.Response(200, json=page), "/jobs/1": httpx.Response(200)})
    outcome, target = await run(pool, board, site)
    assert (outcome, target["status"], target["status_reason"]) == ("gone", "paused", "a staffing agency")
    assert await statuses(pool) == {}


async def wake(pool):
    """Lets the week of rest pass, then runs the housekeeping step that brings due boards back."""
    await rows(pool, "UPDATE crawl_target SET next_crawl_at = now() - interval '1 minute' RETURNING id")
    async with pool.connection() as conn:
        return await wake_resting_boards(conn)


def days_to_next_check(target):
    return (target["next_crawl_at"] - datetime.now(UTC)) / timedelta(days=1)


async def test_an_empty_board_is_checked_once_a_week_until_it_has_a_job(pool, board):
    jobs = []
    site = Site(**{BOARD: lambda _: httpx.Response(200, json=greenhouse(*jobs)), "/jobs/1": httpx.Response(200)})
    outcome, target = await run(pool, board, site)
    assert (outcome, target["status"], target["status_reason"]) == ("success", "paused", C.EMPTY)
    assert 6.2 < days_to_next_check(target) <= 7
    async with pool.connection() as conn:
        assert await wake_resting_boards(conn) == 0  # the week isn't up
    assert await wake(pool) == 1
    outcome, target = await run(pool, board, site)  # still nothing: another week
    assert (outcome, target["status"], target["status_reason"]) == ("success", "paused", C.EMPTY)
    assert 6.2 < days_to_next_check(target) <= 7
    assert await wake(pool) == 1
    jobs.append((1, "Nurse"))
    outcome, target = await run(pool, board, site)
    assert (outcome, target["status"], target["status_reason"], target["active_job_count"]) == ("success", "active", None, 1)
    assert days_to_next_check(target) <= target["min_interval"] / timedelta(days=1)  # as often as the others
    jobs.clear()
    outcome, target = await run(pool, board, site)  # a board that had jobs doesn't rest when it empties
    assert (target["status"], target["status_reason"], target["active_job_count"]) == ("active", None, 0)


async def test_an_empty_board_that_answers_not_modified_rests_again(pool, board):
    def jobs_page(request):
        if request.headers.get("if-none-match") == '"v1"':
            return httpx.Response(304)
        return httpx.Response(200, json=greenhouse(), headers={"etag": '"v1"'})

    site = Site(**{BOARD: jobs_page})
    await run(pool, board, site)
    assert await wake(pool) == 1
    outcome, target = await run(pool, board, site)
    assert (outcome, target["status"], target["status_reason"]) == ("not_modified", "paused", C.EMPTY)
    assert 6.2 < days_to_next_check(target) <= 7


async def test_an_empty_board_that_is_deleted_counts_as_dead(pool, board):
    await run(pool, board, Site(**{BOARD: httpx.Response(200, json=greenhouse())}))
    assert await wake(pool) == 1
    outcome, target = await run(pool, board, Site())
    assert (outcome, target["status"], target["status_reason"]) == ("gone", "dead", "no such board")


async def test_changing_the_schedule_moves_the_next_check(pool, board):
    from app.catalog.schedule import set_interval
    from app.cli import add_boards

    await rows(pool, "UPDATE crawl_target SET last_attempt_at = now() RETURNING id")
    async with pool.connection() as conn:
        await set_interval(conn, 12)
        await add_boards(conn, [("lever", "other")], "manual")
    found = await rows(
        pool,
        """SELECT extract(epoch FROM min_interval) / 3600 AS every, extract(epoch FROM next_crawl_at - now()) / 3600 AS next
           FROM crawl_target ORDER BY id""",
    )
    assert [int(r["every"]) for r in found] == [12, 12]  # new boards get the same interval
    assert 10.7 < found[0]["next"] <= 12 and found[1]["next"] < 0.1  # and are checked at once


def test_internal_boards_are_recognised():
    from app.catalog.companies import looks_internal

    for key, name in [("monzoreferrals", None), ("referralsuseonly", None), ("agodasandbox", "Agoda"), ("axontalentcommunity", None), ("x", "SanMar-Internal"),
                      ("givewellprivateroles", None), ("x", "MDB General Referrals")]:  # fmt: skip
        assert looks_internal(key, name), key
    for key, name in [("sandboxaq", "SandboxAQ"), ("internationalsos", "International SOS")]:
        assert not looks_internal(key, name), key


async def test_more_than_100_boards_need_a_contact(pool, monkeypatch):
    from app.cli import add_boards
    from app.core.config import settings

    async with pool.connection() as conn:
        await add_boards(conn, [("lever", f"c{i}") for i in range(101)], "manual")
    with pytest.raises(C.ContactMissing):
        await C.claim(pool, 10, "test")
    monkeypatch.setattr(settings(), "crawler_contact", "https://example.com/bot")
    assert len(await C.claim(pool, 10, "test")) == 10
    assert settings().user_agent == "job-aggregator-dev/0.1 (+https://example.com/bot)"


async def test_the_owner_can_go_without_a_contact(pool, monkeypatch):
    from app.cli import add_boards
    from app.core.config import settings

    async with pool.connection() as conn:
        await add_boards(conn, [("lever", f"c{i}") for i in range(101)], "manual")
    monkeypatch.setattr(settings(), "allow_no_contact", True)
    assert len(await C.claim(pool, 10, "test")) == 10


async def test_a_company_with_boards_on_two_systems_is_one_company(pool, board):
    from app.cli import add_boards

    jobs = {"jobs": [{"id": "a1", "title": "Writer", "jobUrl": "https://example.com/jobs/a1", "location": "Berlin, Germany"}]}
    first = Site(**{BOARD: httpx.Response(200, json=greenhouse((1, "Nurse"))), "/jobs/1": httpx.Response(200)})
    await run(pool, board, first)
    async with pool.connection() as conn:
        await add_boards(conn, [("ashby", "Acme")], "manual")
        other = (await (await conn.execute("SELECT id FROM crawl_target WHERE source_id = 'ashby'")).fetchone())["id"]
    second = Site(**{"/posting-api/job-board/Acme": httpx.Response(200, json=jobs), "/jobs/a1": httpx.Response(200),
                     "/Acme": httpx.Response(200, text="<title>Acme GmbH Jobs</title>")})  # fmt: skip
    await run(pool, other, second)
    companies = await rows(pool, "SELECT name, active_job_count FROM company")
    assert companies == [{"name": "Acme GmbH", "active_job_count": 2}]


async def test_replay_uses_the_saved_response_and_expires_nothing(pool, board):
    site = Site(**{BOARD: httpx.Response(200, json=greenhouse((1, "Nurse"))), "/jobs/1": httpx.Response(200)})
    await run(pool, board, site)
    await apply(pool, board, listing(job("1", "Nurse"), job("2", "Driver")))
    assert await C.replay(pool, board, RATES) == "updated=1"
    assert await statuses(pool) == {"1": "active", "2": "active"}
