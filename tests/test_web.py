import asyncio
import re
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from app.main import app, lifespan
from app.search.backend import Meilisearch, SearchUnavailable
from app.search.sync import drain, rebuild
from tests.conftest import job, listing
from tests.test_crawl import apply


@pytest.fixture
async def site(pool, board):
    async with pool.connection() as conn:
        await conn.execute("UPDATE company SET name = 'Acme', slug = 'acme'")
    await apply(pool, board, listing(
        job("1", "Senior Backend Engineer", "Berlin, Germany", employment_type_raw="Full-time"),
        job("2", "Senior Backend Engineer", "Munich, Germany"),
        job("3", "Nurse", "London, UK"),
        job("4", "Designer (Remote)", "EMEA"),
        job("5", "<script>alert(1)</script> Cook", "Paris, France"),
    ))  # fmt: skip
    async with pool.connection() as conn:
        await conn.execute("UPDATE crawl_target SET last_success_at = now()")
    search = Meilisearch()
    assert search.index == "jobs_test"
    await rebuild(pool, search)
    async with lifespan(app), httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://test") as client:
        client.pool, client.search = pool, search
        yield client
    await search.aclose()


def titles(html: str) -> list[str]:
    return re.findall(r'class="job-title"><a [^>]*>([^<]*)<', html)


async def test_search_filters_and_links(site):
    page = (await site.get("/jobs?q=backend")).text
    assert titles(page) == ["Senior Backend Engineer"] and "2 openings" in page
    assert 'href="https://example.com/jobs/1"' in page and 'href="https://example.com/jobs/2"' in page
    assert titles((await site.get("/jobs?level=senior")).text) == ["Senior Backend Engineer"]
    assert titles((await site.get("/jobs?q=nurse&workplace=remote")).text) == []


async def test_job_links_open_in_a_new_tab(site):
    for url in ("/jobs", "/companies/acme"):
        page = (await site.get(url)).text
        links = re.findall(r'<a href="https://example\.com/jobs/\d+"[^>]*>', page)
        assert links and all('target="_blank"' in a and "noopener" in a for a in links)


async def test_missing_facts_are_not_a_filter(site):
    page = (await site.get("/jobs")).text
    assert "Not stated" not in page and 'value="unknown"' not in page
    r = await site.get("/jobs?level=unknown&level=senior")  # an old link
    assert r.status_code == 302 and r.headers["location"] == "/jobs?level=senior"


async def test_every_word_must_match_unless_nothing_does(site):
    assert titles((await site.get("/jobs?q=backend+engineer")).text) == ["Senior Backend Engineer"]
    page = (await site.get("/jobs?q=nurse+astronaut")).text
    assert titles(page) == ["Nurse"] and "No job matches every word" in page


async def test_place_filter(site):
    assert set(titles((await site.get("/jobs?place=germany")).text)) == {
        "Senior Backend Engineer",
        "Designer (Remote)",
    }  # EMEA has Germany
    munich = (await site.get("/jobs?place=munich-de")).text
    assert titles(munich) == ["Senior Backend Engineer"]
    assert re.search(r'class="job-title"><a href="([^"]+)"', munich)[1] == "https://example.com/jobs/2"  # the Munich posting


async def test_geo_zone_filter(site, board):
    assert set(titles((await site.get("/jobs?zone=emea")).text)) >= {"Senior Backend Engineer", "Nurse", "Designer (Remote)"}
    assert titles((await site.get("/jobs?zone=mena")).text) == ["Designer (Remote)"]  # open to all of EMEA
    await apply(site.pool, board, listing(job("7", "Clerk", "Paris, France"), job("8", "Clerk", "Dubai"), complete=False))
    await drain(site.pool, site.search)
    page = (await site.get("/jobs?q=clerk&zone=mena")).text  # one card for both; it leads with the one in MENA
    assert re.search(r'class="job-title"><a href="([^"]+)"', page)[1] == "https://example.com/jobs/8"
    assert "Dubai, United Arab Emirates · Paris, France" in page
    page = (await site.get("/jobs?zone=apac")).text
    assert titles(page) == [] and "No jobs match all of this" in page
    r = await site.get("/jobs?zone=mars&zone=europe")
    assert r.headers["location"] == "/jobs?zone=europe"


async def test_remote_is_a_place(site, board):
    await apply(site.pool, board, listing(job("4", "Designer (Remote)", "EMEA"), job("9", "Writer", "Remote")))
    await drain(site.pool, site.search)
    assert (await site.get("/jobs?near=remote")).headers["location"] == "/jobs?place=remote"
    page = (await site.get("/jobs?place=remote")).text
    assert set(titles(page)) == {"Designer (Remote)", "Writer"} and "2 remote jobs" in page
    assert re.search(r"<td>Remote</td>", page)


async def test_typed_place_becomes_a_clean_address(site):
    r = await site.get("/jobs?q=&near=berlin&sort=")
    assert r.status_code == 302 and r.headers["location"] == "/jobs?place=berlin-de"
    r = await site.get("/jobs?near=berlin", headers={"HX-Request": "true"})
    assert r.status_code == 200 and r.headers["hx-push-url"] == "/jobs?place=berlin-de"
    assert "We don&#39;t know a place called" in (await site.get("/jobs?near=xyzzy")).text.replace("don't", "don&#39;t")


async def test_mangled_links_still_work(site):
    for url in (
        "/jobs?page=abc",
        "/jobs?page=9999&level=boss",
        "/jobs?pay_min=-5&sort=x",
        "/jobs?place=nowhere",
        '/jobs?company=a"b',
    ):
        r = await site.get(url, follow_redirects=True)
        assert r.status_code == 200, url


async def test_titles_are_escaped(site):
    page = (await site.get("/companies/acme")).text
    assert "<script>alert" not in page and "&lt;script&gt;alert(1)" in page


async def test_newest_puts_updated_jobs_first(site, board):
    now = datetime.now(UTC)
    nurse = job("3", "Nurse", "London, UK", source_updated_at=now - timedelta(hours=2, minutes=5))
    cook = job("6", "Cook", "London, UK").model_copy(update={"posted_at": now - timedelta(hours=5)})
    back = job("7", "Driver", "London, UK")  # an old date, but it wasn't there when the board was checked just now
    await apply(site.pool, board, listing(nurse, cook, back, complete=False))
    await drain(site.pool, site.search)
    page = (await site.get("/jobs?place=london-gb&sort=newest")).text
    assert titles(page) == ["Driver", "Nurse", "Cook"]
    assert re.findall(r"updated (\d+ \w+ ago)", page) == ["1 minute ago", "2 hours ago"]
    assert titles((await site.get("/companies/acme")).text)[:3] == ["Driver", "Nurse", "Cook"]
    assert titles((await site.get("/jobs?place=london-gb&posted=1d")).text) == ["Cook"]  # the posted date alone


async def test_closed_job_leaves_search(site, board):
    await apply(site.pool, board, listing(job("3", "Nurse", "London, UK")))
    await drain(site.pool, site.search)
    assert titles((await site.get("/jobs")).text) == ["Nurse"]


async def test_company_pages_work_without_search(site, monkeypatch):
    async def down(*_):
        raise SearchUnavailable("down")

    monkeypatch.setattr(Meilisearch, "multi_search", down)
    assert (await site.get("/jobs")).status_code == 503
    page = await site.get("/companies/acme")
    assert page.status_code == 200 and "Nurse" in page.text
    assert "Acme" in (await site.get("/companies")).text and "Acme" not in (await site.get("/companies?letter=B")).text
    assert "Acme" in (await site.get("/companies?q=cm")).text and (await site.get("/companies/none")).status_code == 404


async def test_failed_sync_keeps_the_queue(site, board, monkeypatch):
    await apply(site.pool, board, listing(job("3", "Nurse", "London, UK")))

    async def down(*_):
        raise SearchUnavailable("down")

    monkeypatch.setattr(site.search, "delete", down)
    with pytest.raises(SearchUnavailable):
        await drain(site.pool, site.search)
    async with site.pool.connection() as conn:
        assert (await (await conn.execute("SELECT count(*) AS n FROM search_outbox")).fetchone())["n"] > 0


async def test_a_sudden_long_queue_is_not_slow(site):
    """After the queue was empty for a while, the database expects one row in the next long one."""
    fill = "INSERT INTO search_outbox (index_name, entity_id, op) SELECT 'jobs', n, 'upsert' FROM generate_series(1, 20000) n"
    async with site.pool.connection() as conn:
        for statement in (fill, "DELETE FROM search_outbox", "ANALYZE search_outbox", fill):
            await conn.execute(statement)
    async with asyncio.timeout(60):
        assert await drain(site.pool, site.search) == 20_000
