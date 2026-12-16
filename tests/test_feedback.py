import json

import httpx
import pytest

from app.feedback import MAX_PER_HOUR, Slack, deliver
from tests.test_web import site  # noqa: F401  (fixture)


async def stored(pool):
    async with pool.connection() as conn:
        return await (await conn.execute("SELECT * FROM feedback ORDER BY id")).fetchall()


class FakeSlack:
    def __init__(self, *answers):
        self.answers, self.seen = list(answers), []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.seen.append((request, json.loads(request.content)))
        return self.answers.pop(0) if self.answers else httpx.Response(200, json={"ok": True})

    def client(self) -> Slack:
        return Slack("xoxb-test", httpx.MockTransport(self))


async def add(pool, *messages):
    async with pool.connection() as conn:
        for m in messages:
            await conn.execute("INSERT INTO feedback (message, page) VALUES (%s, '/jobs?zone=emea')", (m,))


async def test_button_is_on_every_page(site):  # noqa: F811
    for url in ("/jobs", "/companies", "/companies/acme", "/sources", "/nope"):
        assert 'id="feedback-open" href="/feedback"' in (await site.get(url)).text, url


async def test_sending_without_javascript(site):  # noqa: F811
    form = await site.get("/feedback", headers={"referer": "http://test/jobs?zone=emea"})
    assert 'name="page" value="/jobs?zone=emea"' in form.text
    r = await site.post("/feedback", data={"message": "  More filters!\r\nPlease ", "page": "/jobs?zone=emea"})
    assert r.status_code == 303 and "Thank you!" in (await site.get(r.headers["location"])).text
    row = (await stored(site.pool))[0]
    assert (row["message"], row["page"], row["sent_at"]) == ("More filters!\nPlease", "/jobs?zone=emea", None)


async def test_bad_messages_are_refused_and_kept_in_the_box(site):  # noqa: F811
    assert (await site.post("/feedback", data={"message": "   "})).status_code == 422
    long = await site.post("/feedback", data={"message": "x" * 2001}, headers={"HX-Request": "true"})
    assert long.status_code == 200 and "under 2,000 characters" in long.text and "x" * 2001 in long.text
    other = await site.post("/feedback", data={"message": "spam"}, headers={"sec-fetch-site": "cross-site"})
    assert other.status_code == 403
    await site.post("/feedback", data={"message": "ok", "page": "https://evil.example/"})
    rows = await stored(site.pool)
    assert [(r["message"], r["page"]) for r in rows] == [("ok", None)]


async def test_a_flood_is_stopped(site):  # noqa: F811
    await add(site.pool, *["hi"] * MAX_PER_HOUR)
    assert "try again later" in (await site.post("/feedback", data={"message": "one more"})).text
    assert len(await stored(site.pool)) == MAX_PER_HOUR


async def test_slack_gets_exactly_what_was_typed(pool):
    await add(pool, "<!channel> *hi* <https://evil.example|click>")
    slack = FakeSlack()
    assert await deliver(pool, slack.client()) == 1
    request, body = slack.seen[0]
    assert request.url == "https://slack.com/api/chat.postMessage" and request.headers["authorization"] == "Bearer xoxb-test"
    assert body["channel"] == "C0123456789"
    assert body["blocks"][0]["text"] == {
        "type": "plain_text",
        "text": "<!channel> *hi* <https://evil.example|click>",
        "emoji": False,
    }
    assert "<" not in body["text"] and body["blocks"][1]["elements"][0]["text"] == "Sent from /jobs?zone=emea"
    assert await deliver(pool, slack.client()) == 0 and len(slack.seen) == 1  # never twice


@pytest.mark.parametrize(
    "answer, reason",
    [
        (httpx.Response(200, json={"ok": False, "error": "not_in_channel"}), "not_in_channel"),
        (httpx.Response(429, headers={"retry-after": "30"}), "ratelimited"),
        (httpx.Response(500), "HTTPStatusError"),
    ],
)
async def test_feedback_waits_until_slack_accepts_it(pool, answer, reason):
    await add(pool, "first", "second")
    slack = FakeSlack(answer)
    assert await deliver(pool, slack.client()) == 0
    row = (await stored(pool))[0]
    assert row["sent_at"] is None and row["attempts"] == 1 and reason in row["last_error"]
    async with pool.connection() as conn:
        await conn.execute("UPDATE feedback SET next_attempt_at = now()")
    assert await deliver(pool, slack.client()) == 2
    assert all(r["sent_at"] and not r["last_error"] for r in await stored(pool))
