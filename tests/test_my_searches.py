"""Saved searches, what counts as new, and the daily alerts, with a stand-in for Telegram."""

import html
import json
import logging
import re
from datetime import UTC, datetime
from urllib.parse import parse_qs

import httpx
import pytest

from app import my_searches
from app.bot import Bot, BotError
from app.core.config import settings
from app.main import app
from app.search import query as sq
from app.search.backend import Meilisearch, SearchUnavailable
from app.search.sync import drain
from app.web import search_routes
from tests.conftest import job, listing
from tests.test_access import outside  # noqa: F401
from tests.test_accounts import enter, rows, visitor  # noqa: F401
from tests.test_crawl import apply
from tests.test_my_jobs import HTMX, anna, mark, read  # noqa: F401
from tests.test_web import site, titles  # noqa: F401

TOKEN = "4242:made-up-token-for-these-tests-only-x"  # gitleaks:allow


class FakeTelegram:
    """Checks messages like the real one, and answers with status 200, 400, 403 or 429 and a reason."""

    def __init__(self):
        self.sent, self.calls, self.refuse, self.updates = [], [], None, []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        assert request.url.path.startswith(f"/bot{TOKEN}/")
        method, body = request.url.path.rpartition("/")[2], json.loads(request.content)
        self.calls.append((method, body))
        if isinstance(self.refuse, Exception):
            raise self.refuse
        if self.refuse and method == "sendMessage":
            code, reason, *rest = self.refuse
            return httpx.Response(
                code, json={"ok": False, "error_code": code, "description": reason, **(rest[0] if rest else {})}
            )
        if method == "sendMessage":
            self.check(body)
            self.sent.append(body)
        result = {"getMe": {"id": 4242, "username": "friends_bot"}, "getUpdates": self.updates}.get(method, True)
        return httpx.Response(200, json={"ok": True, "result": result})

    @staticmethod
    def check(body: dict) -> None:
        assert body["parse_mode"] == "HTML" and body["link_preview_options"] == {"is_disabled": True}
        plain = re.sub(r"</?(b|a)( href=\"https://[^\"<>]*\")?>", "", body["text"])
        assert "<" not in plain and ">" not in plain and not re.search(r"&(?!(lt|gt|amp|quot|#x27);)", plain), plain
        assert 0 < len(html.unescape(plain)) <= 4096
        for button in (b for row in body.get("reply_markup", {}).get("inline_keyboard", []) for b in row):
            assert button["text"] and len(button.keys() & {"url", "callback_data"}) == 1
            assert len(button.get("callback_data", "").encode()) <= 64 and button.get("url", "https://").startswith("https://")

    def text(self, n: int = -1) -> str:
        return html.unescape(re.sub(r"<[^>]+>", "", self.sent[n]["text"]))

    def buttons(self, n: int = -1) -> list[dict]:
        return [b for row in self.sent[n]["reply_markup"]["inline_keyboard"] for b in row]


@pytest.fixture
async def ben(anna, monkeypatch):  # noqa: F811
    """Signed in, on a site with a bot."""
    monkeypatch.setattr(settings(), "telegram_bot_token", TOKEN)
    monkeypatch.setattr(search_routes, "switching", search_routes.access.Limiter(20, 3600))
    anna.tg = FakeTelegram()
    real, app.state.bot = app.state.bot, Bot(TOKEN, httpx.MockTransport(anna.tg))
    anna.bot = app.state.bot
    yield anna
    await app.state.bot.aclose()
    app.state.bot = real


async def save(client, query: str) -> int:
    r = await client.post("/searches", data={"query": query}, headers=HTMX)
    assert r.status_code == 200 and "Search saved" in r.text
    return max(s["id"] for s in await rows(client.pool, "saved_search"))


async def switch(client, search_id: int, state: str = "on") -> httpx.Response:
    return await client.post(f"/searches/{search_id}/alert", data={"state": state}, headers=HTMX)


async def sql(client, statement: str) -> None:
    async with client.pool.connection() as conn:
        await conn.execute(statement)


FIRST = [job("1", "Senior Backend Engineer", "Berlin, Germany", employment_type_raw="Full-time"),
         job("2", "Senior Backend Engineer", "Munich, Germany"), job("3", "Nurse", "London, UK")]  # fmt: skip


async def new_openings(client, *jobs) -> None:
    """What was there so far becomes two days old, and these appear now (an hour ago for the alerts, which wait a bit)."""
    for column in ("first_seen_at", "posted_at"):
        await sql(client, f"UPDATE job_posting SET {column} = {column} - interval '2 days'")
    await sql(client, "UPDATE saved_search SET seen_at = now() - interval '1 day', alerted_until = now() - interval '1 day'")
    await sql(client, "INSERT INTO search_outbox (index_name, entity_id, op) SELECT 'jobs', id, 'upsert' FROM dedup_cluster")
    known = {r["id"] for r in await rows(client.pool, "job_posting")}
    await apply(client.pool, client.board, listing(*FIRST, *jobs))
    ids = [r["id"] for r in await rows(client.pool, "job_posting") if r["id"] not in known]
    await sql(client, f"UPDATE job_posting SET first_seen_at = now() - interval '1 hour' WHERE id = ANY(ARRAY{ids}::bigint[])")
    await drain(client.pool, client.search)


async def alerts(client) -> int:
    await sql(client, "UPDATE saved_search SET alert_at = now() - interval '5 minutes' WHERE alert_at IS NOT NULL")
    return await my_searches.send_alerts(client.pool, client.bot, client.search)


# ---------- saving


async def test_saving_a_search(ben):
    page = await read(ben, "/jobs?q=nurse&zone=emea")
    assert 'value="q=nurse&amp;zone=emea"' in page and "Save this search" in page
    assert "Save this search" not in await read(ben, "/jobs") and "No saved searches yet" in await read(ben, "/my-searches")
    r = await ben.post("/searches", data={"query": "zone=emea&q=nurse&page=3&nonsense=1"}, headers=HTMX)
    assert "Search saved" in r.text and "Alert me on Telegram" in r.text and "<html" not in r.text
    await save(ben, "q=nurse&zone=emea")
    [row] = await rows(ben.pool, "saved_search")
    assert row["query"] == "q=nurse&zone=emea"
    assert "Search saved" in await read(ben, "/jobs?q=nurse&zone=emea") and "Search saved" not in await read(ben, "/jobs?q=nurse")
    page = await read(ben, "/my-searches")
    assert 'href="/jobs?q=nurse&amp;zone=emea">nurse: EMEA</a>' in page and "Nothing new" in page


@pytest.mark.parametrize("query, title", [
    ("q=nurse&place=berlin-de", "nurse in Berlin, Germany"),
    ("place=remote", "Remote jobs"),
    ("q=nurse&place=remote&level=senior&type=part_time&posted=7d", "nurse, remote: Senior, Part-time, Last week"),
    ("place=united-states", "Jobs in the United States"),
    ("company=acme&company=gone&pay_min=100000", "Jobs at Acme, gone: from US$100,000 a year"),
    ("q=x&sort=pay", "x: states pay"),
])  # fmt: skip
async def test_a_search_describes_itself(ben, query, title):
    await save(ben, query)
    assert f">{html.escape(title)}</a>" in await read(ben, "/my-searches")


async def test_renaming_and_deleting(ben):
    one = await save(ben, "q=nurse")
    r = await ben.post(f"/searches/{one}/name", data={"name": "  <b>Mum's</b>\n job "})
    assert r.headers["location"] == "/my-searches"
    page = await read(ben, "/my-searches")
    assert "&lt;b&gt;Mum&#39;s&lt;/b&gt; job</a>" in page and '<div class="facts">nurse</div>' in page
    await ben.post(f"/searches/{one}/name", data={"name": " "})
    assert ">nurse</a>" in await read(ben, "/my-searches")
    await ben.post(f"/searches/{one}/delete")
    assert await rows(ben.pool, "saved_search") == []


async def test_limits_and_other_people(ben, monkeypatch, site):  # noqa: F811
    monkeypatch.setattr(my_searches, "MAX_SEARCHES", 1)
    one = await save(ben, "q=nurse")
    assert "can't keep more" in (await ben.post("/searches", data={"query": "q=cook"}, headers=HTMX)).text
    assert (await ben.post("/searches", data={"query": "page=2"})).status_code == 422  # everything there is
    assert (await ben.post("/searches", data={"query": "q=x"}, headers={"sec-fetch-site": "cross-site"})).status_code == 403
    assert (await site.post("/searches", data={"query": "q=x"})).status_code == 403
    assert "Save this search" not in await read(site, "/jobs?q=nurse") and "My searches" not in await read(site, "/jobs")
    ben.cookies.clear()
    await enter(ben, id=78, name="Cleo")
    assert "No saved searches yet" in await read(ben, "/my-searches")
    assert (await ben.get(f"/searches/{one}?since=0")).status_code == 404 and (await switch(ben, one)).status_code == 404
    await ben.post(f"/searches/{one}/delete")
    await ben.post(f"/searches/{one}/name", data={"name": "mine"})
    [row] = await rows(ben.pool, "saved_search")
    assert row["name"] is None and row["alert_at"] is None
    ben.cookies.clear()
    assert (await ben.get(f"/searches/{one}?since=5")).headers["location"] == f"/login?next=/searches/{one}%3Fsince%3D5"


async def test_without_javascript(ben):
    r = await ben.post("/searches", data={"query": "q=nurse"}, headers={"referer": "https://test/jobs?q=nurse"})
    assert r.status_code == 303 and r.headers["location"] == "/jobs?q=nurse"


# ---------- what is new


async def test_new_jobs_since_the_last_look(ben):
    one = await save(ben, "q=nurse")
    await new_openings(ben, job("10", "Night Nurse", "Berlin, Germany"), job("11", "Cook", "Berlin, Germany"))
    page = await read(ben, "/my-searches")
    link = re.search(rf'href="(/searches/{one}\?since=\d+)"><strong>1 new<', page)[1]
    for _ in range(2):  # loading it again shows the same jobs
        page = await read(ben, link)
        assert titles(page) == ["Night Nurse"] and "1 new job<" in page and "/mark" in page
    assert "1 new" not in await read(ben, "/my-searches")
    assert titles(await read(ben, "/jobs?q=nurse")) != ["Night Nurse"]
    assert (await ben.get(f"/searches/{one}")).headers["location"].startswith(f"/searches/{one}?since=")


async def test_another_opening_is_new_only_where_there_was_none(ben):
    everywhere, berlin, paris = [await save(ben, q) for q in
                                 ("q=backend", "q=backend&place=berlin-de", "q=backend&place=paris-fr")]  # fmt: skip
    france, mena = await save(ben, "q=backend&place=france"), await save(ben, "q=backend&zone=mena")
    await new_openings(ben, job("12", "Senior Backend Engineer", "Paris, France"))
    since = int(datetime.now(UTC).timestamp()) - 86_400
    found = {}
    for one in (everywhere, berlin, paris, france, mena):
        found[one] = titles(await read(ben, f"/searches/{one}?since={since}"))
    assert found == {
        everywhere: [],
        berlin: [],
        paris: ["Senior Backend Engineer"],
        france: ["Senior Backend Engineer"],
        mena: [],
    }
    assert 'class="job-title"><a href="https://example.com/jobs/12"' in await read(ben, f"/searches/{paris}?since={since}")


async def test_what_a_new_board_already_had_is_not_new(ben, board):
    one = await save(ben, "q=nurse")
    assert titles(await read(ben, f"/searches/{one}?since=1")) == []  # posted on 1 December, long before we looked
    await sql(ben, "UPDATE job_posting SET posted_at = first_seen_at - interval '5 hours' WHERE external_id = '3'")
    await sql(ben, "INSERT INTO search_outbox (index_name, entity_id, op) SELECT 'jobs', id, 'upsert' FROM dedup_cluster")
    await drain(ben.pool, ben.search)
    assert titles(await read(ben, f"/searches/{one}?since=1")) == ["Nurse"]


async def test_search_is_down(ben, monkeypatch):
    one = await save(ben, "q=nurse")

    async def down(*_):
        raise SearchUnavailable("down")

    monkeypatch.setattr(Meilisearch, "multi_search", down)
    assert "Search is down right now" in await read(ben, "/my-searches")
    assert (await ben.get(f"/searches/{one}?since=1")).status_code == 503
    await switch(ben, one)
    before = (await rows(ben.pool, "saved_search"))[0]["alerted_until"]
    assert await alerts(ben) == 0 and (await rows(ben.pool, "saved_search"))[0]["alerted_until"] == before


# ---------- alerts


async def test_turning_an_alert_on_and_off(ben):
    one = await save(ben, "q=nurse&place=berlin-de")
    r = await switch(ben, one)
    assert "✓ Alert on" in r.text and 'value="off"' in r.text
    assert ben.tg.sent[0]["chat_id"] == 77 and "Alerts are on for nurse in Berlin, Germany." in ben.tg.text()
    [row] = await rows(ben.pool, "saved_search")
    assert 86_000 < (row["alert_at"] - datetime.now(UTC)).total_seconds() < 86_500
    assert "✓ Alert on" in await read(ben, "/my-searches") and "✓ Alert on" in await read(ben, "/jobs?q=nurse&place=berlin-de")
    assert "Alert me on Telegram" in (await switch(ben, one, "off")).text and len(ben.tg.sent) == 1
    assert (await rows(ben.pool, "saved_search"))[0]["alert_at"] is None


async def test_the_daily_message(ben):
    one = await save(ben, "q=nurse")
    await switch(ben, one)
    assert await my_searches.send_alerts(ben.pool, ben.bot, ben.search) == 0  # not due yet
    await new_openings(ben, job("10", "Night <Nurse> & more", "Berlin, Germany"), job("11", "Cook", "Berlin, Germany"))
    assert await alerts(ben) == 1
    assert ben.tg.text() == "nurse\n1 new job\n\n• Night <Nurse> & more, Acme, Berlin, Germany"
    assert '<a href="https://example.com/jobs/10">' in ben.tg.sent[-1]["text"]
    link, off = ben.tg.buttons()
    assert link["url"].startswith(f"https://test/searches/{one}?since=") and off["callback_data"] == f"off:{one}"
    assert titles(await read(ben, link["url"].removeprefix("https://test"))) == [
        "Night <Nurse> & more".replace("<Nurse>", "&lt;Nurse&gt;").replace("& m", "&amp; m")
    ]
    [row] = await rows(ben.pool, "saved_search")
    assert 86_000 < (row["alert_at"] - datetime.now(UTC)).total_seconds() < 86_400  # the same time tomorrow
    assert await alerts(ben) == 0  # nothing new since then, so no message
    assert len(ben.tg.sent) == 2


async def test_a_long_list_is_cut(ben):
    await switch(ben, await save(ben, "q=nurse"))
    await new_openings(ben, *[job(f"n{i}", f"Nurse {'very ' * 40}{i}", "Berlin, Germany") for i in range(14)])
    assert await alerts(ben) == 1
    assert "14 new jobs" in ben.tg.text() and ben.tg.text().count("•") == 10 and ben.tg.buttons()[0]["text"] == "See all 14"


async def test_marked_jobs_and_very_fresh_ones_wait(ben):
    await switch(ben, await save(ben, "q=nurse"))
    await new_openings(ben, job("10", "Night Nurse", "Berlin, Germany"), job("11", "Head Nurse", "Berlin, Germany"))
    ben.ids = {r["external_id"]: r["id"] for r in await rows(ben.pool, "job_posting")}
    await mark(ben, "10", "applied")
    await sql(ben, "UPDATE job_posting SET first_seen_at = now() - interval '1 minute' WHERE external_id = '11'")
    await sql(ben, "INSERT INTO search_outbox (index_name, entity_id, op) SELECT 'jobs', id, 'upsert' FROM dedup_cluster")
    await drain(ben.pool, ben.search)
    assert await alerts(ben) == 0
    await sql(ben, "UPDATE saved_search SET alerted_until = now() - interval '2 minutes'")
    later = my_searches.SETTLING
    my_searches.SETTLING = later * 0
    try:
        assert await alerts(ben) == 1 and "Head Nurse" in ben.tg.text() and "Night" not in ben.tg.text()
    finally:
        my_searches.SETTLING = later


async def test_alerts_wait_for_a_search_index_that_is_behind(ben):
    await switch(ben, await save(ben, "q=nurse"))
    await new_openings(ben, job("10", "Night Nurse", "Berlin, Germany"))
    await sql(
        ben,
        "INSERT INTO search_outbox (index_name, entity_id, op, enqueued_at) VALUES ('jobs', 1, 'upsert', now() - interval '1 hour')",
    )
    assert await alerts(ben) == 0
    await drain(ben.pool, ben.search)
    assert await alerts(ben) == 1


@pytest.mark.parametrize("answer", [(403, "Forbidden: bot was blocked by the user"), (400, "Bad Request: chat not found"),
                                    (403, "Forbidden: bot can't initiate conversation with a user")])  # fmt: skip
async def test_someone_the_bot_cannot_write_to(ben, answer):
    one, two = await save(ben, "q=nurse"), await save(ben, "q=cook")
    await switch(ben, one), await switch(ben, two)
    await new_openings(ben, job("10", "Night Nurse", "Berlin, Germany"))
    ben.tg.refuse = answer
    assert await alerts(ben) == 0
    assert all(s["alert_at"] is None for s in await rows(ben.pool, "saved_search"))
    page = await read(ben, "/my-searches")
    assert "Your alerts are off." in page and 'href="https://t.me/friends_bot"' in page
    r = await switch(ben, one)
    assert r.status_code == 200 and "@friends_bot" in r.text and "Alert me on Telegram" in r.text
    ben.tg.refuse = None
    assert "✓ Alert on" in (await switch(ben, one)).text and "Your alerts are off." not in await read(ben, "/my-searches")


async def test_telegram_is_down_or_busy(ben):
    one = await save(ben, "q=nurse")
    await switch(ben, one)
    await new_openings(ben, job("10", "Night Nurse", "Berlin, Germany"))
    ben.tg.refuse = httpx.ConnectError("no route")
    assert await alerts(ben) == 0 and "Please try again." in (await switch(ben, one)).text
    ben.tg.refuse = (429, "Too Many Requests", {"parameters": {"retry_after": 30}})
    assert await alerts(ben) == 0
    asked, ben.tg.refuse = len(ben.tg.calls), None
    assert await alerts(ben) == 0 and len(ben.tg.calls) == asked  # it keeps quiet for as long as Telegram said
    ben.bot._quiet_until = 0
    assert await alerts(ben) == 1 and "Night Nurse" in ben.tg.text()


async def test_a_message_that_telegram_refuses_comes_with_the_next_one(ben):
    await switch(ben, await save(ben, "q=nurse"))
    await new_openings(ben, job("10", "Night Nurse", "Berlin, Germany"))
    ben.tg.refuse = (400, "Bad Request: can't parse entities")
    assert await alerts(ben) == 0
    ben.tg.refuse = None
    assert await my_searches.send_alerts(ben.pool, ben.bot, ben.search) == 0  # not again today
    assert await alerts(ben) == 1 and "Night Nurse" in ben.tg.text()


async def test_the_token_never_reaches_the_log(ben, caplog):
    caplog.set_level(logging.DEBUG, logger="app")
    ben.tg.refuse = httpx.ConnectError(f"https://api.telegram.org/bot{TOKEN}/sendMessage")
    await switch(ben, await save(ben, "q=nurse"))
    await my_searches.listen(ben.pool, ben.bot)
    with pytest.raises(BotError) as caught:
        await ben.bot.call("getMe")
    assert "trying again in a minute" in caplog.text
    assert "made-up-token" not in caplog.text + str(caught.value) and caught.value.__suppress_context__


def pressed(data: str, who: int = 77) -> dict:
    keyboard = [[{"text": "Open", "url": "https://test/x"}], [{"text": "Turn off", "callback_data": data}]]
    return {"update_id": 5, "callback_query": {"id": "q1", "from": {"id": who}, "data": data, "message": {
        "message_id": 9, "chat": {"id": who, "type": "private"}, "reply_markup": {"inline_keyboard": keyboard}}}}  # fmt: skip


async def test_the_button_under_a_message(ben):
    one = await save(ben, "q=nurse")
    await switch(ben, one)
    ben.tg.updates = [pressed(f"off:{one}", who=78)]  # someone else, with a made-up request
    await my_searches.listen(ben.pool, ben.bot)
    assert (await rows(ben.pool, "saved_search"))[0]["alert_at"] is not None
    ben.tg.updates = [pressed(f"off:{one}")]
    await my_searches.listen(ben.pool, ben.bot)
    assert (await rows(ben.pool, "saved_search"))[0]["alert_at"] is None
    calls = dict(ben.tg.calls)
    assert calls["answerCallbackQuery"] == {"callback_query_id": "q1", "text": "This alert is off."}
    assert calls["editMessageReplyMarkup"]["reply_markup"]["inline_keyboard"] == [
        [{"text": "Open", "url": "https://test/x"}], [{"text": "Turn it on again", "callback_data": f"on:{one}"}]]  # fmt: skip
    ben.tg.updates = [pressed(f"on:{one}")]
    await my_searches.listen(ben.pool, ben.bot)
    assert (await rows(ben.pool, "saved_search"))[0]["alert_at"] is not None
    assert ben.tg.calls[-3][1]["offset"] == 6  # what was read isn't sent again
    for nonsense in ("off:999999", "off:", "off:²", "x", f"off:{10**30}"):
        ben.tg.updates = [pressed(nonsense)]
        await my_searches.listen(ben.pool, ben.bot)
        assert ben.tg.calls[-1] == ("answerCallbackQuery", {"callback_query_id": "q1", "text": "This search no longer exists."})


async def test_writing_to_the_bot(ben):
    await switch(ben, await save(ben, "q=nurse"))
    for text, chat, says in (
        ("/start", 5, "https://test/my-searches"),
        (None, 5, "/stop turns"),
        ("/stop", 77, "alerts are off"),
    ):
        ben.tg.updates = [{"update_id": 1, "message": {"chat": {"id": chat, "type": "private"}, "text": text}}]
        await my_searches.listen(ben.pool, ben.bot)
        assert ben.tg.sent[-1]["chat_id"] == chat and says in ben.tg.text()
    assert (await rows(ben.pool, "saved_search"))[0]["alert_at"] is None
    sent = len(ben.tg.sent)
    ben.tg.updates = [{"update_id": 2, "message": {"chat": {"id": -5, "type": "group"}, "text": "/start"}}]
    await my_searches.listen(ben.pool, ben.bot)
    assert len(ben.tg.sent) == sent


async def test_without_a_bot_searches_still_work(anna):  # noqa: F811
    one = await save(anna, "q=nurse")
    page = await read(anna, "/my-searches")
    assert "nurse" in page and "Telegram" not in page and (await switch(anna, one)).status_code == 404


async def test_turning_on_too_often(ben, monkeypatch):
    monkeypatch.setattr(search_routes, "switching", search_routes.access.Limiter(1, 3600))
    one = await save(ben, "q=nurse")
    await switch(ben, one), await switch(ben, one, "off")
    assert "many times" in (await switch(ben, one)).text and len(ben.tg.sent) == 1


def test_a_place_we_no_longer_know():
    query, place = my_searches.understand("q=nurse&place=atlantis")
    assert query.place == "atlantis" and place is None


async def test_a_search_with_a_lost_place_finds_nothing(ben):
    await switch(ben, await save(ben, "q=nurse"))
    await sql(ben, "UPDATE saved_search SET query = 'q=nurse&place=atlantis'")
    await new_openings(ben, job("10", "Night Nurse", "Berlin, Germany"))
    assert await alerts(ben) == 0 and "Nothing new" in await read(ben, "/my-searches")


def test_the_message_says_when_there_are_more():
    assert (sq.New([{}] * 3, True).count, sq.New([{}]).count, sq.New([]).count) == ("3+", "1", "0")
    assert parse_qs(my_searches.canonical(sq.SearchQuery(q="a b", page=4))) == {"q": ["a b"]}


@pytest.mark.parametrize("typed, webhook, says", [
    (TOKEN, "", None), ("the-client-secret", "", "isn't a bot token"), (TOKEN, "https://other.example", "another program"),
    (TOKEN.replace("4242", "5"), "", r"^Nothing was saved\.$"),
])  # fmt: skip
async def test_connecting_the_bot(monkeypatch, typed, webhook, says):
    from app import cli

    def telegram(request: httpx.Request) -> httpx.Response:
        method = request.url.path.rpartition("/")[2]
        return httpx.Response(200, json={"ok": True, "result": {"username": "friends_bot", "url": webhook, "asked": method}})

    saved = {}
    for name, value in (("site_host", "test"), ("telegram_client_id", "4242"), ("telegram_client_secret", "x")):
        monkeypatch.setattr(settings(), name, value)
    monkeypatch.setattr(cli.getpass, "getpass", lambda _: f" {typed}\n")
    monkeypatch.setattr("builtins.input", lambda _: "")  # Enter means no
    monkeypatch.setattr(cli, "Bot", lambda token: Bot(token, httpx.MockTransport(telegram)))
    monkeypatch.setattr(cli, "save_setting", saved.__setitem__)
    if says:
        with pytest.raises(SystemExit, match=says):
            await cli.alerts(None)
        assert saved == {}
    else:
        await cli.alerts(None)
        assert saved == {"TELEGRAM_BOT_TOKEN": TOKEN}
