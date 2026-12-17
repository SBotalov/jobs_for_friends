"""Signing in with Telegram, with a stand-in for Telegram."""

import base64
import hashlib
import json
import time
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from app import accounts
from app.core.config import settings
from app.ingestion import housekeeping
from app.main import app
from app.web import access
from tests.test_access import PASSWORD, counts, outside, sign_in  # noqa: F401
from tests.test_web import site  # noqa: F401

ANNA = {"iss": accounts.ISSUER, "aud": "4242", "sub": "999", "id": 77, "name": "Anna <b>K</b>", "preferred_username": "anna_k",
        "picture": "https://example.com/anna.jpg"}  # fmt: skip


def id_token(**changes) -> str:
    claims = {k: v for k, v in (ANNA | {"exp": int(time.time()) + 3600} | changes).items() if v is not None}
    return "e30." + base64.urlsafe_b64encode(json.dumps(claims).encode()).rstrip(b"=").decode() + ".sig"


class FakeTelegram:
    """Checks what we send like the real one, and answers with status 200 even when it refuses, like the real one."""

    def __init__(self):
        self.challenge, self.claims, self.answer, self.asked = "", {}, None, 0

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.asked += 1
        if self.answer is not None:
            return self.answer
        form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
        login = base64.b64decode(request.headers["authorization"].split()[1]).decode()
        hashed = base64.urlsafe_b64encode(hashlib.sha256(form["code_verifier"].encode()).digest()).rstrip(b"=").decode()
        right = (str(request.url) == "https://oauth.telegram.org/token" and login == "4242:the-secret"
                 and form["code"] == "good-code" and hashed == self.challenge and form["grant_type"] == "authorization_code"
                 and form["redirect_uri"] == "https://test/login/telegram/callback")  # fmt: skip
        return httpx.Response(200, json={"id_token": id_token(**self.claims)} if right else {"error": "invalid_grant"})


@pytest.fixture
async def visitor(outside, monkeypatch):  # noqa: F811
    for name, value in {"site_password": "", "site_host": "test", "telegram_client_id": "4242",
                        "telegram_client_secret": "the-secret"}.items():  # fmt: skip
        monkeypatch.setattr(settings(), name, value)
    monkeypatch.setattr(access, "telegram_attempts", access.Limiter(30, 900))
    outside.telegram = FakeTelegram()
    real, app.state.telegram = app.state.telegram, accounts.Telegram(httpx.MockTransport(outside.telegram))
    yield outside
    await app.state.telegram.aclose()
    app.state.telegram = real


async def start(visitor, to="/jobs") -> dict[str, str]:
    r = await visitor.post("/login/telegram", data={"next": to})
    assert r.status_code == 303 and r.headers["location"].startswith("https://oauth.telegram.org/auth?")
    asked = {k: v[0] for k, v in parse_qs(urlsplit(r.headers["location"]).query).items()}
    visitor.telegram.challenge = asked["code_challenge"]
    return asked


async def enter(visitor, to="/jobs", code="good-code", **changes) -> httpx.Response:
    visitor.telegram.claims = changes
    asked = await start(visitor, to)
    return await visitor.get("/login/telegram/callback", params={"code": code, "state": asked["state"]})


async def rows(pool, table) -> list[dict]:
    async with pool.connection() as conn:
        return await (await conn.execute(f"SELECT * FROM {table}")).fetchall()


async def test_signing_in_leads_to_the_page_that_was_asked_for(visitor):
    assert (await visitor.get("/jobs?q=nurse")).headers["location"] == "/login?next=/jobs%3Fq%3Dnurse"
    page = (await visitor.get("/login")).text
    assert "Sign in with Telegram" in page and 'type="password"' not in page
    r = await enter(visitor, "/jobs?q=nurse&zone=emea")
    assert r.status_code == 303 and r.headers["location"] == "/jobs?q=nurse&zone=emea"
    cookie = next(c for c in r.headers.get_list("set-cookie") if c.startswith("account="))
    assert all(x in cookie for x in ("HttpOnly", "Secure", "SameSite=lax"))
    page = (await visitor.get("/jobs?q=nurse")).text
    assert "Nurse" in page and 'href="/account"' in page
    assert (await visitor.get("/login")).headers["location"] == "/jobs"


async def test_what_telegram_is_asked_for(visitor):
    asked = await start(visitor)
    assert asked["client_id"] == "4242" and asked["redirect_uri"] == "https://test/login/telegram/callback"
    assert asked["scope"] == "openid profile telegram:bot_access" and asked["code_challenge_method"] == "S256"
    assert (await start(visitor))["state"] != asked["state"]


async def test_only_what_we_say_is_kept(visitor):
    await enter(visitor)
    [user] = await rows(visitor.pool, "app_user")
    assert (user["telegram_id"], user["name"], user["username"]) == (77, "Anna <b>K</b>", "anna_k")
    assert "example.com" not in repr(user) and "999" not in repr(user)
    [session] = await rows(visitor.pool, "user_session")
    token = visitor.cookies["account"]
    assert bytes(session["token_hash"]) == hashlib.sha256(token.encode()).digest() and token not in repr(session)
    page = (await visitor.get("/account")).text
    assert "Anna &lt;b&gt;K&lt;/b&gt;" in page and "@anna_k" in page


async def test_the_same_person_keeps_one_account(visitor):
    await enter(visitor)
    visitor.cookies.clear()
    await enter(visitor, name="Anna Kim", preferred_username=None)
    [user] = await rows(visitor.pool, "app_user")
    assert (user["name"], user["username"]) == ("Anna Kim", None)
    assert len(await rows(visitor.pool, "user_session")) == 2  # a phone and a laptop
    visitor.cookies.clear()
    await enter(visitor, id=78)
    assert len(await rows(visitor.pool, "app_user")) == 2


@pytest.mark.parametrize("changes", [{"iss": "https://evil.example"}, {"aud": "1"}, {"aud": None}, {"id": None}, {"id": "x"},
                                     {"exp": 1}, {"exp": None}])  # fmt: skip
async def test_a_wrong_token_signs_nobody_in(visitor, changes):
    r = await enter(visitor, **changes)
    assert r.status_code == 502 and "Please try again" in r.text and "account" not in visitor.cookies
    assert await rows(visitor.pool, "app_user") == [] and (await visitor.get("/jobs")).status_code == 303


@pytest.mark.parametrize("answer", [httpx.Response(200, json={"error": "invalid_grant"}), httpx.Response(500, text="<html>"),
                                    httpx.Response(200, json=[]), httpx.Response(200, json={"id_token": "x"})])  # fmt: skip
async def test_telegram_refuses_or_is_broken(visitor, answer):
    visitor.telegram.answer = answer
    assert (await enter(visitor)).status_code == 502 and "account" not in visitor.cookies


async def test_the_way_back_only_works_in_the_browser_that_started(visitor):
    asked = await start(visitor)
    back = "/login/telegram/callback"
    good = {"code": "good-code", "state": asked["state"]}
    other_browser = {"cookie": "login="}
    for params, headers in ((good, other_browser), ({**good, "state": "x"}, {}), ({"code": "good-code"}, {}), ({}, {})):
        asked = await start(visitor)
        params = {**params, "state": asked["state"]} if params.get("state") == good["state"] else params
        if headers:
            visitor.cookies.clear()
        r = await visitor.get(back, params=params, headers=headers)
        assert r.status_code == 400 and "Sign in with Telegram" in r.text
    assert visitor.telegram.asked == 0


async def test_the_way_back_works_once(visitor):
    asked = await start(visitor)
    back = {"code": "good-code", "state": asked["state"]}
    assert (await visitor.get("/login/telegram/callback", params=back)).status_code == 303
    assert (await visitor.get("/login/telegram/callback", params=back)).status_code == 400


async def test_never_leads_to_another_site(visitor):
    for to in ("//evil.example", "https://evil.example", "/\\evil.example"):
        visitor.cookies.clear()
        assert (await enter(visitor, to)).headers["location"] == "/jobs"
    visitor.cookies.clear()
    asked = await start(visitor)
    visitor.cookies.clear()
    made_up = {"cookie": f"login={asked['state']}.v.%2F%2Fevil.example"}
    visitor.telegram.answer = httpx.Response(200, json={"id_token": id_token()})
    r = await visitor.get("/login/telegram/callback", params={"code": "c", "state": asked["state"]}, headers=made_up)
    assert r.headers["location"] == "/jobs"


async def test_signing_out_ends_the_session_everywhere_it_was_copied(visitor):
    await enter(visitor)
    token = visitor.cookies["account"]
    assert (await visitor.post("/logout", headers={"sec-fetch-site": "cross-site"})).status_code == 403
    assert (await visitor.post("/logout")).headers["location"] == "/login" and "account" not in visitor.cookies
    assert (await visitor.get("/jobs", headers={"cookie": f"account={token}"})).status_code == 303
    assert len(await rows(visitor.pool, "app_user")) == 1


async def test_deleting_the_account(visitor):
    await enter(visitor)
    assert (await visitor.post("/account/delete", headers={"sec-fetch-site": "cross-site"})).status_code == 403
    assert len(await rows(visitor.pool, "app_user")) == 1
    assert (await visitor.post("/account/delete")).headers["location"] == "/login"
    assert await rows(visitor.pool, "app_user") == [] and await rows(visitor.pool, "user_session") == []
    assert (await visitor.get("/jobs")).status_code == 303


async def test_old_sessions_end_and_are_cleaned_up(visitor):
    await enter(visitor)
    async with visitor.pool.connection() as conn:
        await conn.execute("UPDATE user_session SET expires_at = now() - interval '1 second'")
    assert (await visitor.get("/jobs")).status_code == 303
    await housekeeping.run(visitor.pool)
    assert await rows(visitor.pool, "user_session") == [] and len(await rows(visitor.pool, "app_user")) == 1


async def test_password_and_telegram_side_by_side_then_only_telegram(visitor, monkeypatch):
    monkeypatch.setattr(settings(), "site_password", PASSWORD)
    page = (await visitor.get("/login")).text
    assert "Sign in with Telegram" in page and 'type="password"' in page
    assert (await sign_in(visitor)).status_code == 303 and (await visitor.get("/jobs")).status_code == 200
    assert (await visitor.get("/account")).headers["location"] == "/jobs"  # no account behind the shared password
    monkeypatch.setattr(settings(), "site_password", "")
    assert (await visitor.get("/jobs")).status_code == 303 and (await sign_in(visitor)).status_code == 401


async def test_without_keys_there_is_no_telegram(outside):  # noqa: F811
    assert "Telegram" not in (await outside.get("/login")).text
    assert (await outside.post("/login/telegram")).status_code == 404
    assert (await outside.get("/login/telegram/callback")).status_code == 404


async def test_visits_stay_anonymous_and_owner_pages_private(visitor, site):  # noqa: F811
    await enter(visitor)
    await visitor.get("/jobs")
    assert (await counts(visitor.pool))[0]["pages"] == 1
    assert "77" not in {str(v) for r in await rows(visitor.pool, "traffic_visitor") for v in r.values()}
    assert (await visitor.get("/stats")).status_code == 404
    assert (await site.get("/account")).headers["location"] == "/jobs" and "My account" not in (await site.get("/jobs")).text


async def test_too_many_sign_ins(visitor, monkeypatch):
    monkeypatch.setattr(access, "telegram_attempts", access.Limiter(1, 900))
    assert (await enter(visitor, code="bad")).status_code == 502
    assert (await enter(visitor)).status_code == 429 and visitor.telegram.asked == 1
