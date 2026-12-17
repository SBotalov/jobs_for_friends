"""BambooHR: what we read from its lists, and that all its companies together are asked slowly."""

import argparse
import asyncio

import httpx
import pytest

from app.cli import add_boards, switch_source
from app.ingestion import crawl as C
from app.ingestion import snapshots as saved
from app.ingestion.adapters.bamboohr import BambooHR
from app.ingestion.adapters.base import SchemaError
from app.ingestion.http import PoliteClient, RateLimited, pace_key
from app.normalize.job import normalize
from tests.conftest import RATES

NOWHERE = {"city": None, "state": None}
NO_ATS = {"country": None, "state": None, "province": None, "city": None}


def opening(ext="24", title="Backend Engineer", kind="0", location=None, ats=None, status="Full-Time"):
    return {"id": ext, "jobOpeningName": title, "departmentId": "18593", "departmentLabel": "Delivery", "employmentStatusLabel": status,
            "employmentType": None, "location": location or {"city": "Berlin", "state": "Berlin"}, "atsLocation": ats or NO_ATS,
            "isRemote": None, "locationType": kind}  # fmt: skip


def page(*jobs):
    return {"meta": {"totalCount": len(jobs)}, "result": list(jobs)}


def only(payload):
    return BambooHR().parse(payload, "acme").items[0]


class Sites:
    """Several companies at BambooHR. Remembers every request and every wait."""

    def __init__(self, **companies):
        self.companies, self.names, self.seen, self.slept = companies, {}, [], []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        company, path = request.url.host.split(".")[0], request.url.path
        self.seen.append((company, path))
        if path == "/robots.txt":
            return httpx.Response(200, text="User-Agent: *\nDisallow:\n")
        answer = self.companies.get(company)
        if answer is None:
            return httpx.Response(302, headers={"location": "https://www.bamboohr.com/"})
        if isinstance(answer, int):
            return httpx.Response(answer)
        if path == "/careers/company-info":
            return httpx.Response(200, json={"meta": [], "result": {"name": self.names.get(company, f"{company.title()} GmbH")}})
        return httpx.Response(200, json=answer)

    async def sleep(self, seconds):
        self.slept.append(seconds)

    def lists(self):
        return [company for company, path in self.seen if path == "/careers/list"]


@pytest.fixture(autouse=True)
def snapshots(tmp_path, monkeypatch):
    monkeypatch.setattr(saved, "SNAPSHOTS", tmp_path)


async def rows(pool, sql, *params):
    async with pool.connection() as conn:
        return await (await conn.execute(sql, params)).fetchall()


async def add(pool, *keys):
    async with pool.connection() as conn:
        await add_boards(conn, [("bamboohr", k) for k in keys], "manual")
    return {r["external_key"]: r["id"] for r in await rows(pool, "SELECT id, external_key FROM crawl_target")}


async def check(pool, sites, *boards):
    client = PoliteClient(pool, httpx.MockTransport(sites), sleep=sites.sleep)
    async with pool.connection() as conn:
        targets = [await C.load_target(conn, b) for b in boards]
    outcomes = await asyncio.gather(*(C.crawl(pool, client, t, RATES) for t in targets))
    await client.aclose()
    return outcomes


# --- one list ------------------------------------------------------------------------------------------


def test_facts_of_a_job():
    job = only(page(opening(title="  Backend  Engineer ")))
    assert (job.external_id, job.title, job.source_url) == ("24", "Backend Engineer", "https://acme.bamboohr.com/careers/24")
    assert (job.department_raw, job.employment_type_raw, job.posted_at) == ("Delivery", "Full-Time", None)
    n = normalize(job, RATES)
    assert (n.workplace, n.employment_types, [r.place.slug for r in n.locations]) == ("onsite", ["full_time"], ["berlin-de"])


def test_remote_jobs_keep_their_place_in_another_field():
    job = only(
        page(
            opening(
                kind="1", location=NOWHERE, ats={**NO_ATS, "city": "New York", "state": "New York", "country": "United States"}
            )
        )
    )
    n = normalize(job, RATES)
    assert (n.workplace, n.remote_scope, [r.place.slug for r in n.locations]) == ("remote", ["US"], ["new-york-ny-us"])
    anywhere = normalize(only(page(opening(kind="1", location=NOWHERE))), RATES)
    assert (anywhere.workplace, [r.place.slug for r in anywhere.locations]) == ("remote", ["remote"])


@pytest.mark.parametrize(
    ("city", "state", "slug"),
    [("White River", "Ontario", "ontario-ca"), ("George Town", "Grand Cayman", "george-town-ky-2"), ("London", "Ontario", "london-ca"),
     ("Auckland", "Auckland", "auckland-nz"), ("Pretoria", None, "pretoria-za"), ("Austin", "Texas", "austin-tx-us")],
)  # fmt: skip
def test_the_state_decides_between_towns_of_the_same_name(city, state, slug):
    n = normalize(only(page(opening(location={"city": city, "state": state}))), RATES)
    assert [r.place.slug for r in n.locations] == [slug]


def test_hybrid_and_unknown_kinds():
    assert normalize(only(page(opening(kind="2"))), RATES).workplace == "hybrid"
    assert normalize(only(page(opening(kind="7"))), RATES).workplace == "unknown"


def test_a_short_list_is_not_complete_and_another_format_is_an_error():
    cut = page(opening("1"), opening("2"))
    cut["meta"]["totalCount"] = 3
    assert BambooHR().parse(page(opening("1")), "acme").complete and not BambooHR().parse(cut, "acme").complete
    with pytest.raises(SchemaError):
        BambooHR().parse({"jobs": []}, "acme")


# --- whole runs ----------------------------------------------------------------------------------------


async def test_first_check_takes_the_name_and_opens_no_job_page(pool):
    board = (await add(pool, "acme"))["acme"]
    sites = Sites(acme=page(opening()))
    assert await check(pool, sites, board) == ["success"]
    assert sites.seen == [("acme", "/robots.txt"), ("acme", "/careers/list"), ("acme", "/careers/company-info")]
    assert (await rows(pool, "SELECT name FROM company")) == [{"name": "Acme GmbH"}]
    assert (await rows(pool, "SELECT attribution FROM job_posting"))[0]["attribution"] == "Acme GmbH careers (via BambooHR)"
    assert (await rows(pool, "SELECT legal_tier::text, default_delay_ms FROM source WHERE id = 'bamboohr'"))[0] == {
        "legal_tier": "t2_undocumented", "default_delay_ms": 2000}  # fmt: skip
    assert await C.replay(pool, board, RATES) == "updated=1"
    assert (await rows(pool, "SELECT source_url FROM job_posting"))[0]["source_url"] == "https://acme.bamboohr.com/careers/24"


async def test_unknown_company_is_dead_at_once(pool):
    board = (await add(pool, "nobody"))["nobody"]
    assert await check(pool, Sites(), board) == ["gone"]
    assert (await rows(pool, "SELECT status::text, status_reason FROM crawl_target"))[0] == {
        "status": "dead",
        "status_reason": "no such board",
    }


async def test_agencies_are_recognised_by_their_real_name(pool):
    board = (await add(pool, "bright"))["bright"]
    sites = Sites(bright=page(opening()))
    sites.names = {"bright": "Bright Staffing"}
    assert await check(pool, sites, board) == ["gone"]
    assert (await rows(pool, "SELECT status::text, status_reason FROM crawl_target"))[0] == {
        "status": "paused",
        "status_reason": "a staffing agency",
    }
    assert await rows(pool, "SELECT 1 FROM job_posting") == []


async def test_all_companies_share_one_pace(pool):
    boards = await add(pool, "one", "two", "three")
    sites = Sites(one=page(opening()), two=page(opening()), three=page(opening()))
    assert await check(pool, sites, *boards.values()) == ["success"] * 3
    assert len(sites.seen) == 9 and len(sites.slept) == 8  # the robots.txt of each company counts too
    assert sites.slept[-1] > 14  # nobody really waited here, so the ninth request is planned 16 seconds after the first
    assert pace_key("one.bamboohr.com") == pace_key("two.bamboohr.com") != pace_key("notbamboohr.com") == "notbamboohr.com"
    waiting = await rows(pool, "SELECT host, crawl_delay_ms FROM crawl_host WHERE cluster_key IS NULL")
    assert waiting == [{"host": "cluster:bamboohr.com", "crawl_delay_ms": 2000}]


@pytest.mark.parametrize(("status", "outcome"), [(429, "rate_limited"), (403, "blocked")])
async def test_a_refusal_by_one_company_is_a_break_for_all(pool, status, outcome):
    boards = await add(pool, "one", "two")
    sites = Sites(one=status, two=page(opening()))
    assert await check(pool, sites, boards["one"]) == [outcome]
    await rows(
        pool,
        "UPDATE crawl_host SET backoff_until = backoff_until + interval '10 minutes' WHERE backoff_until IS NOT NULL RETURNING host",
    )
    assert await check(pool, sites, boards["two"]) == ["rate_limited"]
    assert [company for company, _ in sites.seen] == ["one", "one"]  # the second company wasn't asked, not even for robots.txt


async def test_another_system_goes_on_during_the_break(pool):
    boards = await add(pool, "one")
    await check(pool, Sites(one=403), boards["one"])
    client = PoliteClient(pool, httpx.MockTransport(lambda _: httpx.Response(200, json={})), sleep=Sites().sleep)
    assert (await client.get("https://api.lever.co/v0/postings/x", delay_ms=1000)).status == 200
    with pytest.raises(RateLimited):
        for _ in range(9):  # every refusal makes the break longer
            await client._back_off("one.bamboohr.com", None)
        await client.get("https://two.bamboohr.com/careers/list", delay_ms=2000)
    await client.aclose()


# --- the switch ----------------------------------------------------------------------------------------


class NoSearch:
    async def aclose(self):
        pass


async def test_switching_the_source_off_and_on(pool, monkeypatch):
    async def drain(*_):
        pass

    monkeypatch.setattr("app.cli.Meilisearch", NoSearch)
    monkeypatch.setattr("app.cli.drain", drain)
    boards = await add(pool, "acme")
    sites = Sites(acme=page(opening()))
    await check(pool, sites, boards["acme"])
    await switch_source(argparse.Namespace(source="bamboohr", state="off"))
    assert [r["status"] for r in await rows(pool, "SELECT status::text FROM job_posting")] == ["hidden"]
    await rows(pool, "UPDATE crawl_target SET next_crawl_at = now() RETURNING id")
    assert await C.claim(pool, 10, "test", "bamboohr") == []
    await switch_source(argparse.Namespace(source="bamboohr", state="on"))
    assert len(await C.claim(pool, 10, "test", "bamboohr")) == 1
    await check(pool, sites, boards["acme"])
    assert [r["status"] for r in await rows(pool, "SELECT status::text FROM job_posting")] == ["active"]


async def test_first_checks_of_a_long_list_can_be_spread(pool):
    from datetime import timedelta

    async with pool.connection() as conn:
        await add_boards(conn, [("bamboohr", k) for k in "abcd"], "manual", timedelta(hours=4))
    hours = await rows(
        pool, "SELECT round(extract(epoch FROM next_crawl_at - now()) / 3600)::int AS h FROM crawl_target ORDER BY id"
    )
    assert [r["h"] for r in hours] == [0, 1, 2, 3]
