"""Rippling: what we read from its lists, where the company's name comes from, and the shared pace."""

import httpx
import pytest

from app.cli import add_boards
from app.ingestion import crawl as C
from app.ingestion import snapshots as saved
from app.ingestion.adapters.base import SchemaError
from app.ingestion.adapters.rippling import Rippling
from app.ingestion.http import PoliteClient, pace_key
from app.normalize.job import normalize
from tests.conftest import RATES

ATLANTA = {"name": "Remote (Atlanta, GA)", "country": "United States", "countryCode": "US", "state": "Georgia", "stateCode": "GA",
           "city": "Atlanta", "workplaceType": "REMOTE"}  # fmt: skip
TORONTO = {"name": "Toronto, Canada", "country": "Canada", "countryCode": "CA", "state": "Ontario", "stateCode": "ON",
           "city": "Toronto", "workplaceType": "ON_SITE"}  # fmt: skip


def row(ext="a1", title="Backend Engineer", *places, board="acme"):
    return {"id": ext, "name": title, "url": f"https://ats.rippling.com/{board}/jobs/{ext}", "language": "en-US",
            "department": {"name": "Engineering", "displayName": "Engineering"}, "locations": list(places or [TORONTO])}  # fmt: skip


def page(*rows, total=None):
    return {
        "items": list(rows),
        "page": 0,
        "pageSize": 1000,
        "totalItems": len(rows) if total is None else total,
        "totalPages": 1,
    }


def places(n):
    return [r.place and r.place.slug for r in n.locations]


class Site:
    """api.rippling.com with several companies. Remembers every request and every wait."""

    def __init__(self, **boards):
        self.boards, self.names, self.seen, self.slept = boards, {}, [], []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        assert request.url.host == "api.rippling.com"  # never the careers pages, which turn programs away
        self.seen.append(request.url.path)
        if request.url.path == "/robots.txt":
            return httpx.Response(404)
        key, _, ext = request.url.path.removeprefix("/platform/api/ats/v2/board/").partition("/jobs")
        answer = self.boards.get(key)
        if answer is None:
            return httpx.Response(404, json={"error_code": "RESOURCE_NOT_FOUND", "message": "Job Board not found"})
        if isinstance(answer, int):
            return httpx.Response(answer)
        if ext:
            return httpx.Response(200, json={"name": "Backend Engineer", "companyName": self.names.get(key, "Acme, Inc.")})
        return httpx.Response(200, json=answer)

    async def sleep(self, seconds):
        self.slept.append(seconds)


@pytest.fixture(autouse=True)
def snapshots(tmp_path, monkeypatch):
    monkeypatch.setattr(saved, "SNAPSHOTS", tmp_path)


async def rows(pool, sql):
    async with pool.connection() as conn:
        return await (await conn.execute(sql)).fetchall()


async def add(pool, *keys):
    async with pool.connection() as conn:
        await add_boards(conn, [("rippling", k) for k in keys], "manual")
    return {r["external_key"]: r["id"] for r in await rows(pool, "SELECT id, external_key FROM crawl_target")}


async def check(pool, site, board):
    client = PoliteClient(pool, httpx.MockTransport(site), sleep=site.sleep)
    async with pool.connection() as conn:
        target = await C.load_target(conn, board)
    outcome = await C.crawl(pool, client, target, RATES)
    await client.aclose()
    return outcome


# --- one list ------------------------------------------------------------------------------------------


def test_facts_of_a_job():
    job = Rippling().parse(page(row(title="  Backend  Engineer "))).items[0]
    assert (job.external_id, job.title, job.source_url) == ("a1", "Backend Engineer", "https://ats.rippling.com/acme/jobs/a1")
    assert (job.department_raw, job.posted_at) == ("Engineering", None)
    n = normalize(job, RATES)
    assert (n.workplace, places(n)) == ("onsite", ["toronto-ca"])


def test_one_job_in_several_places_is_one_job():
    listing = Rippling().parse(
        page(row("a1", "Engineer", TORONTO), row("b2"), row("a1", "Engineer", ATLANTA), row("a1", "Engineer", ATLANTA))
    )
    assert [j.external_id for j in listing.items] == ["a1", "b2"] and listing.complete
    n = normalize(listing.items[0], RATES)
    assert (n.workplace, places(n)) == ("remote", ["toronto-ca", "atlanta-ga-us"])


def test_remote_in_a_country():
    place = {"name": "Remote (United States)", "country": "United States", "countryCode": "US", "state": None, "city": None,
             "workplaceType": "REMOTE"}  # fmt: skip
    n = normalize(Rippling().parse(page(row("a1", "Engineer", place))).items[0], RATES)
    assert (n.workplace, n.remote_scope, places(n)) == ("remote", ["US"], ["united-states"])


def test_outside_the_us_is_not_the_us():
    place = {"name": "Remote (Outside the US)", "country": "Spain", "countryCode": "ES", "state": None, "city": None,
             "workplaceType": "REMOTE"}  # fmt: skip
    n = normalize(Rippling().parse(page(row("a1", "Engineer", place))).items[0], RATES)
    assert (n.workplace, n.remote_scope, places(n)) == ("remote", ["ES"], ["spain"])


def test_an_office_with_a_name_of_its_own_uses_the_address():
    office = {**TORONTO, "name": "HQ 3rd floor", "workplaceType": "HYBRID"}
    n = normalize(Rippling().parse(page(row("a1", "Engineer", office))).items[0], RATES)
    assert (n.workplace, places(n)) == ("hybrid", ["toronto-ca"])


def test_a_cut_list_is_not_complete_and_bad_rows_are_reported():
    assert not Rippling().parse(page(row(), total=2)).complete
    broken = Rippling().parse(page(row(), {"name": "No id"}, "not even an object"))
    assert (len(broken.items), len(broken.failures), broken.complete) == (1, 2, False)
    with pytest.raises(SchemaError):
        Rippling().parse([row()])


# --- whole runs ----------------------------------------------------------------------------------------


async def test_first_check_reads_the_name_from_one_job(pool):
    board = (await add(pool, "acme"))["acme"]
    site = Site(acme=page(row("a1"), row("b2")))
    assert await check(pool, site, board) == "success"
    api = "/platform/api/ats/v2/board/acme/jobs"
    assert site.seen == ["/robots.txt", api, f"{api}/a1"]
    assert await rows(pool, "SELECT name FROM company") == [{"name": "Acme, Inc."}]
    assert await check(pool, site, board) == "success" and site.seen[3:] == [api]  # the name is read once
    assert (await rows(pool, "SELECT legal_tier::text, default_delay_ms FROM source WHERE id = 'rippling'"))[0] == {
        "legal_tier": "t2_undocumented", "default_delay_ms": 2000}  # fmt: skip


async def test_an_empty_board_gets_its_name_with_its_first_job(pool):
    board = (await add(pool, "acme"))["acme"]
    assert await check(pool, Site(acme=page()), board) == "success"
    assert (await rows(pool, "SELECT status::text, status_reason FROM crawl_target"))[0] == {
        "status": "paused", "status_reason": "no jobs yet"}  # fmt: skip
    assert await rows(pool, "SELECT name FROM company") == [{"name": "Acme"}]
    assert await check(pool, Site(acme=page(row())), board) == "success"
    assert await rows(pool, "SELECT name FROM company") == [{"name": "Acme, Inc."}]


async def test_unknown_boards_and_agencies_are_left_out(pool):
    boards = await add(pool, "nobody", "bright")
    site = Site(bright=page(row(board="bright")))
    site.names = {"bright": "Bright Staffing"}
    assert [await check(pool, site, boards[k]) for k in ("nobody", "bright")] == ["gone", "gone"]
    assert [(r["status"], r["status_reason"]) for r in await rows(
        pool, "SELECT status::text, status_reason FROM crawl_target ORDER BY id")] == [
            ("dead", "no such board"), ("paused", "a staffing agency")]  # fmt: skip


async def test_a_refusal_is_a_break_for_all_companies(pool):
    boards = await add(pool, "one", "two")
    site = Site(one=403, two=page(row()))
    assert await check(pool, site, boards["one"]) == "blocked"
    await rows(
        pool, "UPDATE crawl_host SET backoff_until = now() + interval '10 minutes' WHERE backoff_until IS NOT NULL RETURNING host"
    )
    asked = len(site.seen)
    assert await check(pool, site, boards["two"]) == "rate_limited" and len(site.seen) == asked
    assert pace_key("api.rippling.com") == "cluster:rippling.com"
    pace = await rows(pool, "SELECT crawl_delay_ms FROM crawl_host WHERE host = 'cluster:rippling.com'")
    assert pace == [{"crawl_delay_ms": 2000}]
