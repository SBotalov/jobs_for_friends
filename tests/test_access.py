"""The door to the internet: who gets in, and what is counted about them."""

import httpx
import pytest

from app.core.config import settings
from app.main import app
from app.traffic import Traffic, report
from app.web import access
from tests.test_web import site  # noqa: F401

PASSWORD = "abcd-efgh-2345"  # made up for these tests; gitleaks:allow


@pytest.fixture
async def outside(site, monkeypatch):  # noqa: F811
    """A visitor from the internet: a connection without a client address, as through the socket."""
    monkeypatch.setattr(settings(), "site_password", PASSWORD)
    monkeypatch.setattr(settings(), "session_secret", "s" * 64)
    monkeypatch.setattr(access, "attempts", access.Limiter(10, 900))
    monkeypatch.setattr(access, "requests", access.Limiter(300, 60))
    app.state.traffic = Traffic(site.pool, typing=0)
    async with site.pool.connection() as conn:
        await conn.execute("TRUNCATE traffic_salt, traffic_visitor, traffic_count")
    transport = httpx.ASGITransport(app, client=None)
    async with httpx.AsyncClient(transport=transport, base_url="https://test", headers={"x-forwarded-for": "203.0.113.7"}) as c:
        c.pool = site.pool
        yield c


async def sign_in(client, password=PASSWORD, **data):
    return await client.post("/login", data={"password": password, **data})


async def counts(pool):
    await app.state.traffic.settle()
    async with pool.connection() as conn:
        r = await report(conn)
    today = r["daily"][0]
    return {k: int(today[k]) for k in ("visitors", "pages", "searches", "clicks")}, r["top"]


@pytest.mark.parametrize("path", ["/", "/jobs", "/jobs?q=nurse", "/companies", "/companies/acme", "/sources", "/feedback",
                                  "/fragments/places?near=b", "/stats", "/healthz", "/nothing", "//jobs", "/static/../jobs",
                                  "/LOGIN", "/login/x", "/robots.txt/x"])  # fmt: skip
async def test_nothing_is_shown_without_the_password(outside, path):
    r = await outside.get(path)
    assert r.status_code == 303 and r.headers["location"].startswith("/login") and "Nurse" not in r.text
    assert (await outside.post("/feedback", data={"message": "hi"})).status_code == 303


async def test_the_login_page_and_its_looks_are_public(outside):
    page = await outside.get("/login")
    assert page.status_code == 200 and 'type="password"' in page.text and "Companies" not in page.text
    assert (await outside.get("/static/app.css")).status_code == 200
    assert "Disallow: /" in (await outside.get("/robots.txt")).text


async def test_signing_in_leads_to_the_page_that_was_asked_for(outside):
    asked = (await outside.get("/jobs?q=senior+backend&zone=europe")).headers["location"]
    assert 'value="/jobs?q=senior+backend&amp;zone=europe"' in (await outside.get(asked)).text
    r = await sign_in(outside, next="/jobs?q=nurse")
    cookie = r.headers["set-cookie"]
    assert r.status_code == 303 and r.headers["location"] == "/jobs?q=nurse"
    assert all(x in cookie for x in ("HttpOnly", "Secure", "SameSite=lax")) and PASSWORD not in cookie
    assert "Nurse" in (await outside.get("/jobs?q=nurse")).text


@pytest.mark.parametrize("typed, ok", [("ABCD efgh 2345", True), ("abcdefgh2345", True), ("abcd-efgh-2346", False), ("", False)])
async def test_password(outside, typed, ok):
    assert (await sign_in(outside, typed)).status_code == (303 if ok else 401)


@pytest.mark.parametrize(
    "to", ["//evil.example", "/\\evil.example", "https://evil.example", "/jobs\nX: y", "javascript:1", "/login"]
)
def test_login_never_leads_to_another_site(to):
    assert access.safe_next(to) == "/jobs"


async def test_guessing_is_stopped_for_that_visitor_only(outside):
    codes = [(await sign_in(outside, f"guess-{i}")).status_code for i in range(11)]
    assert codes == [401] * 10 + [429] and (await sign_in(outside)).status_code == 429
    faked = {"x-forwarded-for": "198.51.100.1, 203.0.113.7"}  # the part before the comma comes from the visitor
    assert (await outside.post("/login", data={"password": PASSWORD}, headers=faked)).status_code == 429
    other = {"x-forwarded-for": "198.51.100.1"}
    assert (await outside.post("/login", data={"password": PASSWORD}, headers=other)).status_code == 303


async def test_bad_old_and_revoked_sessions(outside, monkeypatch):
    good = access.new_session()
    expires, _, signature = good.partition(".")
    old = f"1.{access._sign('1')}"
    for cookie, code in (
        (good, 200),
        (f"{int(expires) + 9}.{signature}", 303),
        (old, 303),
        ("x.y", 303),
        ("²." + signature, 303),
    ):
        r = await outside.get("/jobs", headers={"cookie": f"session={cookie}".encode()})
        assert r.status_code == code, cookie
    monkeypatch.setattr(settings(), "site_password", "new1-pass-word")
    assert (await outside.get("/jobs", headers={"cookie": f"session={good}"})).status_code == 303


async def test_without_a_password_in_the_settings_nobody_gets_in(outside, monkeypatch):
    await sign_in(outside)
    monkeypatch.setattr(settings(), "site_password", "")
    assert not settings().is_public and (await outside.get("/jobs")).status_code == 303
    assert (await sign_in(outside, "")).status_code == 401


async def test_owner_pages_stay_private_even_when_signed_in(outside, site):  # noqa: F811
    await sign_in(outside)
    assert (await outside.get("/stats")).status_code == 404 and (await outside.get("/healthz")).status_code == 404
    assert (await site.get("/stats")).status_code == 303 and (await site.get("/healthz")).status_code == 200


async def test_too_many_requests(outside, monkeypatch):
    monkeypatch.setattr(access, "requests", access.Limiter(3, 60))
    assert [(await outside.get("/login")).status_code for _ in range(4)] == [200, 200, 200, 429]


async def test_visits_are_counted_without_addresses(outside):
    await sign_in(outside)
    for url in ("/jobs", "/jobs?q=Nurse", "/companies/acme", "/nothing"):
        await outside.get(url)
    await outside.get("/jobs?q=nurse", headers={"hx-request": "true"})
    await outside.get("/jobs", headers={"x-forwarded-for": "198.51.100.1"})
    await outside.post("/click/acme")
    await outside.post("/click/not-a-company")
    today, top = await counts(outside.pool)
    assert today == {"visitors": 2, "pages": 4, "searches": 1, "clicks": 1}
    assert top["search"] == [{"what": "nurse", "n": 1}] and top["click"] == [{"what": "Acme", "n": 1}]
    async with outside.pool.connection() as conn:
        rows = await (await conn.execute("SELECT * FROM traffic_visitor")).fetchall()
    assert "203.0.113.7" not in repr(rows) and all(len(r["visitor"]) == 16 for r in rows)


async def test_only_the_finished_search_counts(outside):
    app.state.traffic = Traffic(outside.pool, typing=0.2)
    await sign_in(outside)
    for q in ("nu", "nur", "nurse"):
        await outside.get(f"/jobs?q={q}", headers={"hx-request": "true"})
    assert (await counts(outside.pool))[1]["search"] == [{"what": "nurse", "n": 1}]


async def test_refused_and_own_visits_are_not_counted(outside, site):  # noqa: F811
    await outside.get("/jobs")
    await site.get("/jobs")
    assert (await counts(outside.pool))[0] == {"visitors": 0, "pages": 0, "searches": 0, "clicks": 0}


async def test_yesterdays_key_is_deleted(outside):
    async with outside.pool.connection() as conn:
        await conn.execute("INSERT INTO traffic_salt VALUES (current_date - 1, 'old')")
    await sign_in(outside)
    await outside.get("/jobs")
    await counts(outside.pool)
    async with outside.pool.connection() as conn:
        assert len(await (await conn.execute("SELECT 1 FROM traffic_salt")).fetchall()) == 1
