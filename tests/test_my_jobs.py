"""Saving jobs, marking them as applied and hiding them."""

import re

import pytest

from app import my_jobs
from app.ingestion import housekeeping
from app.search.sync import drain
from tests.conftest import job, listing
from tests.test_access import counts, outside  # noqa: F401
from tests.test_accounts import enter, rows, visitor  # noqa: F401
from tests.test_crawl import apply
from tests.test_web import site, titles  # noqa: F401

HTMX = {"hx-request": "true"}


@pytest.fixture
async def anna(visitor, site, board):  # noqa: F811
    """Signed in. `ids` are the postings by the number they have on their board: 1 and 2 share a card, 3 is a nurse."""
    await enter(visitor)
    visitor.search, visitor.board = site.search, board
    visitor.ids = {r["external_id"]: r["id"] for r in await rows(visitor.pool, "job_posting")}
    return visitor


async def read(client, url: str) -> str:
    r = await client.get(url)
    assert r.status_code == 200, url  # a redirect would be an empty page
    return r.text


async def mark(client, ext: str, state: str, **kw):
    return await client.post(f"/jobs/{client.ids[ext]}/mark", data={"state": state}, headers=HTMX, **kw)


async def board_now_lists(client, *exts: str, title="Nurse") -> None:
    places = {"1": "Berlin, Germany", "2": "Munich, Germany"}
    jobs = [job(e, "Senior Backend Engineer" if e in places else title, places.get(e, "London, UK")) for e in exts]
    await apply(client.pool, client.board, listing(*jobs))
    await drain(client.pool, client.search)


async def later(client, interval: str) -> None:
    async with client.pool.connection() as conn:
        await conn.execute(f"UPDATE user_job SET marked_at = marked_at - interval '{interval}'")
        await conn.execute(f"UPDATE job_posting SET expired_at = expired_at - interval '{interval}'")


def pressed(page: str) -> list[str]:
    return re.findall(r'class="flat on"[^>]*>([^<]+)<', page)


async def test_saving_and_taking_it_back(anna):
    assert "Nothing saved yet" in await read(anna, "/my-jobs")
    r = await mark(anna, "3", "saved")
    assert r.status_code == 200 and pressed(r.text) == ["✓ Saved"] and "<html" not in r.text
    assert pressed(await read(anna, "/jobs")) == pressed(await read(anna, "/companies/acme")) == ["✓ Saved"]
    page = await read(anna, "/my-jobs")
    assert titles(page) == ["Nurse"] and "Saved (1)" in page and "London, United Kingdom" in page and "1 minute ago" in page
    r = await mark(anna, "3", "none")
    assert pressed(r.text) == [] and "I applied" in r.text
    assert "Nothing saved yet" in await read(anna, "/my-jobs") and pressed(await read(anna, "/jobs")) == []


async def test_applied_replaces_saved(anna):
    await mark(anna, "3", "saved")
    assert pressed((await mark(anna, "3", "applied")).text) == ["✓ Applied"]
    page = await read(anna, "/my-jobs?state=applied")
    assert titles(page) == ["Nurse"] and "Saved (0)" in page and "Applied (1)" in page
    assert (await anna.get("/my-jobs?state=nonsense")).status_code == 200


async def test_a_card_has_one_mark_on_the_opening_that_was_chosen(anna):
    munich = await read(anna, "/jobs?q=backend&place=munich-de")
    assert f'hx-post="/jobs/{anna.ids["2"]}/mark"' in munich and f'hx-post="/jobs/{anna.ids["1"]}/mark"' not in munich
    await mark(anna, "2", "saved")
    page = await read(anna, "/jobs?q=backend")  # leads with Berlin, but the buttons still mean Munich
    assert pressed(page) == ["✓ Saved"] and f'hx-post="/jobs/{anna.ids["2"]}/mark"' in page
    page = await read(anna, "/my-jobs")
    assert 'class="job-title"><a href="https://example.com/jobs/2"' in page and "2 openings" in page
    assert "Munich, Germany · Berlin, Germany" in page
    await mark(anna, "1", "applied")
    assert [(r["job_id"], r["state"]) for r in await rows(anna.pool, "user_job")] == [(anna.ids["1"], "applied")]


async def test_hidden_jobs_leave_the_results_after_an_hour(anna):
    before = await read(anna, "/jobs")
    assert "4 jobs" in before
    r = await mark(anna, "3", "hidden")
    assert "Undo" in r.text and "is-hidden" in r.text and "I applied" not in r.text
    page = await read(anna, "/jobs")  # still there as a grey line, so that the next page doesn't shift
    assert "Nurse" in titles(page) and "is-hidden" in page and "4 jobs" in page
    await later(anna, "2 hours")
    page = await read(anna, "/jobs")
    assert "Nurse" not in titles(page) and len(titles(page)) == 3 and "3 jobs" in page
    assert titles(await read(anna, "/jobs?q=nurse&zone=emea")) == []
    assert "is-hidden" in await read(anna, "/companies/acme")  # the company page lists everything
    assert titles(await read(anna, "/my-jobs?state=hidden")) == ["Nurse"]
    await mark(anna, "3", "none")
    assert "Nurse" in titles(await read(anna, "/jobs"))


async def test_a_hidden_card_stays_hidden_when_its_openings_change(anna):
    await mark(anna, "1", "hidden")
    await later(anna, "2 hours")
    await board_now_lists(anna, "2", "3")  # Berlin has closed, Munich is still open
    assert titles(await read(anna, "/jobs")) == ["Nurse"]
    await board_now_lists(anna, "3")
    await board_now_lists(anna, "3", "2")  # the group was empty for a while
    assert titles(await read(anna, "/jobs")) == ["Nurse"]
    r = await mark(anna, "2", "none")  # Undo on the opening that is left
    assert "I applied" in r.text and await rows(anna.pool, "user_job") == []


async def test_a_mark_survives_a_new_title(anna):
    await mark(anna, "3", "saved")
    await board_now_lists(anna, "3", title="Night Nurse")
    page = await read(anna, "/jobs")
    assert titles(page) == ["Night Nurse"] and pressed(page) == ["✓ Saved"]
    assert titles(await read(anna, "/my-jobs")) == ["Night Nurse"]
    await mark(anna, "3", "applied")
    assert len(await rows(anna.pool, "user_job")) == 1


async def test_closed_jobs_stay_in_the_list(anna):
    await mark(anna, "3", "applied")
    await board_now_lists(anna, "1")
    for _ in range(2):  # first closed, then deleted
        page = await read(anna, "/my-jobs?state=applied")
        assert titles(page) == ["Nurse"] and "Closed." in page and "London, United Kingdom" in page and "Acme" in page
        assert "https://example.com/jobs/3" in page and "the same job open" not in page
        await later(anna, "40 days")
        await housekeeping.run(anna.pool)
    assert anna.ids["3"] not in {r["id"] for r in await rows(anna.pool, "job_posting")}
    assert pressed((await mark(anna, "3", "saved")).text) == ["✓ Saved"]
    assert titles(await read(anna, "/my-jobs")) == ["Nurse"]
    assert "Removed." in (await mark(anna, "3", "none")).text
    assert await rows(anna.pool, "user_job") == []
    assert "Removed." in (await mark(anna, "3", "saved")).text and await rows(anna.pool, "user_job") == []


async def test_a_closed_job_that_is_open_again_elsewhere(anna):
    await mark(anna, "1", "saved")
    await board_now_lists(anna, "2")
    page = await read(anna, "/my-jobs")
    assert "Closed." in page and 'href="/jobs?q=Senior+Backend+Engineer&amp;company=acme"' in page


async def test_everyone_has_their_own_list(anna):
    await mark(anna, "3", "saved")
    anna.cookies.clear()
    await enter(anna, id=78, name="Ben")
    assert "Nothing saved yet" in await read(anna, "/my-jobs") and pressed(await read(anna, "/jobs")) == []
    await mark(anna, "3", "none")
    assert len(await rows(anna.pool, "user_job")) == 1
    await mark(anna, "3", "hidden")
    await anna.post("/account/delete")
    assert [r["state"] for r in await rows(anna.pool, "user_job")] == ["saved"]


async def test_only_from_this_site_and_only_signed_in(anna, site):  # noqa: F811
    url = f"/jobs/{anna.ids['3']}/mark"
    assert (await anna.post(url, data={"state": "saved"}, headers={"sec-fetch-site": "cross-site"})).status_code == 403
    assert (await anna.post(url, data={"state": "sold"})).status_code == 422 and (await anna.post(url)).status_code == 422
    assert (await anna.post(f"/jobs/{2**63}/mark", data={"state": "saved"})).status_code == 422
    assert (await site.post(url, data={"state": "saved"})).status_code == 403  # the owner's door has no accounts
    page = await read(site, "/jobs")
    assert "/mark" not in page and "My jobs" not in page and (await site.get("/my-jobs")).headers["location"] == "/jobs"
    anna.cookies.clear()
    assert (await anna.post(url, data={"state": "saved"})).headers["location"] == "/login"
    assert await rows(anna.pool, "user_job") == []


async def test_without_javascript(anna):
    url, here = f"/jobs/{anna.ids['3']}/mark", "/jobs?q=nurse"
    r = await anna.post(url, data={"state": "saved"}, headers={"referer": f"https://test{here}"})
    assert r.status_code == 303 and r.headers["location"] == here
    r = await anna.post(url, data={"state": "saved"}, headers={"referer": "https://evil.example/x"})
    assert r.headers["location"] == "/my-jobs"


async def test_going_back_shows_the_marks_as_they_are_now(anna, site):  # noqa: F811
    for url in ("/jobs", "/companies/acme", "/my-jobs"):
        assert (await anna.get(url)).headers["cache-control"] == "no-store"
    assert "cache-control" not in (await site.get("/jobs")).headers
    assert "no-store" not in (await anna.get("/static/app.css")).headers.get("cache-control", "")


async def test_a_list_has_pages_and_an_end(anna, monkeypatch):
    monkeypatch.setattr(my_jobs, "PER_PAGE", 1)
    monkeypatch.setattr(my_jobs, "MAX_MARKS", 2)
    await mark(anna, "3", "saved")
    await mark(anna, "4", "saved")
    assert "can't keep more" in (await mark(anna, "5", "saved")).text
    assert "can't keep more" not in (await mark(anna, "4", "saved")).text
    first, second = [await read(anna, f"/my-jobs?page={n}") for n in (1, 2)]
    assert titles(first) == ["Designer (Remote)"] and titles(second) == ["Nurse"]
    assert 'href="/my-jobs?page=2"' in first and "Page 2 of 2" in second


async def test_marks_are_not_in_the_visitor_counts(anna):
    await mark(anna, "3", "saved")
    await anna.get("/my-jobs")
    totals, top = await counts(anna.pool)
    assert totals["pages"] == 1 and [t["what"] for t in top["page"]] == ["my jobs"] and top["click"] == []
