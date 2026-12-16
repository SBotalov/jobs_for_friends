"""One file with the jobs of many employers: what is kept, and that the source's one-download-an-hour limit holds."""

import gzip
import io
import os
from html import escape

import httpx
import pytest

from app.catalog.companies import AGENCY_SITES, unwanted_employer
from app.cli import add_boards
from app.ingestion import crawl as C
from app.ingestion import snapshots as saved
from app.ingestion.adapters.base import SchemaError
from app.ingestion.adapters.workable import Workable
from app.ingestion.http import PoliteClient
from app.ingestion.models import RawLocation
from app.ingestion.reconcile import take_down
from app.normalize.job import content_hash, normalize
from tests.conftest import RATES
from tests.conftest import job as source_job

FEED = "https://www.workable.com/boards/workable.xml"
BERLIN, MUNICH = ("Berlin", "Berlin", "DE"), ("Munich", "BY", "DE")


def row(ref, company="Acme", title="Nurse", place=BERLIN, **kw):
    site = kw.pop("website", f"https://www.{company.lower().replace(' ', '')}.com/")
    tags = {"title": title, "date": "Thu, 24 Sep 2026 16:32:18 UTC", "referencenumber": ref,
            "url": f"https://apply.workable.com/j/{ref}", "company": company, "city": place[0], "state": place[1],
            "country": place[2], "remote": "false", "postalcode": "", "description": "SECRET " * 200, "education": "",
            "jobtype": "Full-time", "category": "", "experience": "", "website": site, **kw}  # fmt: skip
    return "<job>" + "".join(f"<{k}>{escape(v)}</{k}>" for k, v in tags.items()) + "</job>"


def xml(*rows):
    return (
        '<?xml version="1.0" encoding="UTF-8"?><source><publisher>Workable</publisher>' + "".join(rows) + "</source>"
    ).encode()


def employers(*rows):
    return {e.name: e for e in Workable().employers(io.BytesIO(xml(*rows)))}


@pytest.fixture(autouse=True)
def folder(tmp_path, monkeypatch):
    monkeypatch.setattr(saved, "SNAPSHOTS", tmp_path)
    return tmp_path


class Site:
    """Workable: a file with a date, and a count of how often it was asked for."""

    def __init__(self, *rows):
        self.downloads, self.version = 0, 0
        self.put(*rows)

    def put(self, *rows):
        self.body, self.version = gzip.compress(xml(*rows)), self.version + 1

    def __call__(self, request):
        if request.url.path == "/robots.txt":
            return httpx.Response(200, text="User-agent: *\nDisallow: /admin")
        assert str(request.url) == FEED and request.headers["accept-encoding"] == "gzip"
        self.downloads += 1
        if request.headers.get("if-modified-since") == f"v{self.version}":
            return httpx.Response(304)
        headers = {"content-encoding": "gzip", "last-modified": f"v{self.version}"}
        return httpx.Response(200, stream=httpx.ByteStream(self.body), headers=headers)


@pytest.fixture
async def feed(pool):
    async with pool.connection() as conn:
        await add_boards(conn, [("workable", "all")], "manual")
        return (await (await conn.execute("SELECT id FROM crawl_target")).fetchone())["id"]


async def rows(pool, sql):
    async with pool.connection() as conn:
        return await (await conn.execute(sql)).fetchall()


async def an_hour_later(pool, folder):
    async with pool.connection() as conn:
        await conn.execute("UPDATE crawl_host SET next_allowed_at = now()")
    for f in folder.glob("*.feed.jsonl.gz"):
        os.utime(f, (0, 0))


async def check(pool, feed, site):
    async def no_waiting(_):
        pass

    client = PoliteClient(pool, httpx.MockTransport(site), no_waiting)
    async with pool.connection() as conn:
        target = await C.load_target(conn, feed)
    outcome = await C.crawl(pool, client, target, RATES)
    await client.aclose()
    return outcome


async def jobs(pool):
    return {r["external_id"]: r["status"] for r in await rows(pool, "SELECT external_id, status::text FROM job_posting")}


# --- reading the file ---------------------------------------------------------------------------------


def test_rows_are_split_by_employer_and_descriptions_are_dropped():
    found = employers(row("A1"), row("B1", "Globex"), row("A2", title="Cook & Baker"))
    assert [len(e.rows) for e in found.values()] == [2, 1] and found["Acme"].key == "acme|acme.com"
    assert "SECRET" not in repr(found) and found["Acme"].rows[1]["title"] == "Cook & Baker"


def test_one_job_in_two_cities_is_one_job():
    acme = employers(row("A1"), row("A1", place=MUNICH), row("A2", remote="true"))["Acme"]
    listing = Workable().parse(acme.rows)
    assert listing.complete and [len(j.locations) for j in listing.items] == [2, 1]
    assert listing.items[0].source_url == "https://apply.workable.com/j/A1" and listing.items[0].posted_at.year == 2026
    assert [normalize(j, RATES).workplace for j in listing.items] == ["unknown", "remote"]


def test_the_order_of_the_cities_is_not_a_change():
    there, back = ([row("A1"), row("A1", place=MUNICH)][::step] for step in (1, -1))
    one, other = (Workable().parse(employers(*rows)["Acme"].rows).items[0] for rows in (there, back))
    assert content_hash(one) == content_hash(other)


def test_two_companies_with_one_name_stay_apart():
    assert len(list(Workable().employers(io.BytesIO(xml(row("1"), row("2", website="http://acme.org")))))) == 2


def test_a_cut_off_file_is_refused():
    with pytest.raises(SchemaError, match="not a complete XML file"):
        list(Workable().employers(io.BytesIO(xml(row("1"), row("2"))[:-300])))


@pytest.mark.parametrize("parts, country, slug", [
    (("Makati", "Metro Manila", "Philippines"), "PH", "makati-city-ph"),
    (("Stockholm", "NJ", "United States"), "US", "united-states"),
    (("Ikoyi", "LA", "Nigeria"), "NG", "nigeria"),
    (("Jakarta", "Jawa", "Indonesia"), "ID", "jakarta-id"),
    (("Tbilisi", "Georgia"), "GE", "tbilisi-ge"),
])  # fmt: skip
def test_an_address_is_one_place_in_its_country(parts, country, slug):
    place = RawLocation(text=", ".join(parts), fallback=parts[-1], country=country, is_address=True)
    found = normalize(source_job("1", place=None).model_copy(update={"locations": [place]}), RATES).locations
    assert [r.place.slug for r in found] == [slug]


@pytest.mark.parametrize("title, stated, level", [
    ("Nurse", "Entry level", "entry"), ("Senior Nurse", "Entry level", "senior"), ("Nurse", "Mid-Senior level", "unknown"),
    ("Sales Executive", "Executive", "unknown"), ("Operations", "Director", "director"),
])  # fmt: skip
def test_the_level_field_only_fills_gaps(title, stated, level):
    assert normalize(source_job("1", title, seniority_raw=stated), RATES).seniority == level


def test_new_fields_dont_make_old_jobs_look_changed():
    """Computed on 2026-12-16, before `seniority_raw` and `is_address` existed."""
    assert content_hash(source_job("1")).hex() == "531a8f6297eeed4c5bda272813b30e652d05e84ccffebe411bbe587f4695295b"


@pytest.mark.parametrize("name, site, listed", [
    ("Acme", "https://acme.com", True), ("Ministry of Manpower", "https://mom.gov.sg", True),
    ("Yorkshire Homes", "https://yorkshirehomes.co.uk", True), ("London Car Hire", "", True),
    ("Belmond", "https://careers.belmond.com", True), ("Rentokil", "https://jobs.rentokil.com", True),
    ("Elite Talent", "", False), ("Next Job Abroad", "", False), ("Pearl", "https://www.pearltalent.example/", False),
    ("Acme", f"https://www.{min(AGENCY_SITES)}/", False), ("Company", "https://linkedin.com", False), ("", "", False),
])  # fmt: skip
def test_agencies_and_nameless_employers_are_left_out(name, site, listed):
    assert (unwanted_employer(name, site) is None) == listed


# --- keeping the jobs in step --------------------------------------------------------------------------


async def test_each_employer_gets_a_company_and_only_the_feed_is_scheduled(pool, feed, folder):
    site = Site(row("A1"), row("B1", "Globex"), row("C1", "Elite Talent"))
    assert await check(pool, feed, site) == "success"
    assert {r["name"] for r in await rows(pool, "SELECT name FROM company WHERE active_job_count = 1")} == {"Acme", "Globex"}
    assert (await rows(pool, "SELECT attribution FROM job_posting ORDER BY id"))[0][
        "attribution"
    ] == "Acme careers (via Workable)"
    assert not [f for f in folder.rglob("*") if "download" in f.name]  # the file with the descriptions is gone
    async with pool.connection() as conn:
        await conn.execute("UPDATE crawl_target SET next_crawl_at = now()")
    assert [t["id"] for t in await C.claim(pool, 10, "w", "workable")] == [feed]


async def test_closed_jobs_and_departed_employers(pool, feed, folder):
    site = Site(row("A1"), row("A2", title="Cook"), row("B1", "Globex"), row("B2", "Globex"))
    await check(pool, feed, site)
    await an_hour_later(pool, folder)
    site.put(row("A1"), row("A3", title="Porter"))
    await check(pool, feed, site)
    assert await jobs(pool) == {"A1": "active", "A2": "expired", "A3": "active", "B1": "expired", "B2": "expired"}


async def test_never_two_downloads_within_the_hour(pool, feed, folder):
    site = Site(row("A1"))
    await check(pool, feed, site)
    assert await check(pool, feed, site) == "success" and site.downloads == 1  # an interrupted run uses the saved file
    (folder / "workable.feed.jsonl.gz").unlink()
    assert await check(pool, feed, site) == "rate_limited" and site.downloads == 1
    await an_hour_later(pool, folder)
    assert await check(pool, feed, site) == "success" and site.downloads == 2


async def test_an_unchanged_file_verifies_every_employer(pool, feed, folder):
    site = Site(row("A1"), row("B1", "Globex"))
    await check(pool, feed, site)
    await an_hour_later(pool, folder)
    async with pool.connection() as conn:
        await conn.execute("UPDATE crawl_target SET last_success_at = now() - interval '1 day'")
    assert await check(pool, feed, site) == "not_modified"
    stale = "SELECT 1 FROM crawl_target WHERE last_success_at < now() - interval '1 hour'"
    assert not await rows(pool, stale) and set((await jobs(pool)).values()) == {"active"}


async def test_a_broken_or_tiny_file_changes_nothing(pool, feed, folder):
    site = Site(*(row(f"A{i}", title=f"Nurse {i}") for i in range(6)))
    await check(pool, feed, site)
    await an_hour_later(pool, folder)
    site.body, site.version = gzip.compress(xml(row("A1"))[:-40]), 2
    assert await check(pool, feed, site) == "parse_error"
    await an_hour_later(pool, folder)
    site.put(row("A1"), row("A2"))
    assert await check(pool, feed, site) == "parse_error"
    assert set((await jobs(pool)).values()) == {"active"}


async def test_an_employer_that_loses_most_jobs_needs_a_second_file(pool, feed, folder):
    many = [row(f"A{i}", title=f"Nurse {i}") for i in range(30)]
    others = [row(f"B{i}", "Globex", title=f"Cook {i}") for i in range(30)]
    site = Site(*many, *others)
    await check(pool, feed, site)
    for expired in (0, 29):
        await an_hour_later(pool, folder)
        site.put(many[0], *others)
        await check(pool, feed, site)
        assert list((await jobs(pool)).values()).count("expired") == expired


async def test_an_employer_that_opted_out_stays_out(pool, feed, folder):
    site = Site(row("A1"), row("B1", "Globex"))
    await check(pool, feed, site)
    async with pool.connection() as conn:
        acme = await (await conn.execute("SELECT id FROM crawl_target WHERE external_key = 'acme|acme.com'")).fetchone()
        await take_down(conn, acme["id"], "opted_out", "asked by email")
    await an_hour_later(pool, folder)
    site.put(row("A1"), row("A2"), row("B1", "Globex"))
    await check(pool, feed, site)
    assert await jobs(pool) == {"A1": "expired", "B1": "active"}
