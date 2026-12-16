"""Feedback from visitors: stored first, then sent to Slack by the worker, so nothing is lost if Slack is down."""

import logging

import httpx
from psycopg import AsyncConnection
from psycopg_pool import AsyncConnectionPool

from app.core.config import SITE_NAME, settings

log = logging.getLogger(__name__)

MAX_LENGTH = 2000
MAX_PER_HOUR = 30  # for the whole site; a flood would otherwise end up in the channel


class TooMany(Exception):
    pass


async def save(conn: AsyncConnection, message: str, page: str | None) -> None:
    recent = await (
        await conn.execute("SELECT count(*) AS n FROM feedback WHERE created_at > now() - interval '1 hour'")
    ).fetchone()
    if recent["n"] >= MAX_PER_HOUR:
        raise TooMany
    await conn.execute("INSERT INTO feedback (message, page) VALUES (%s, %s)", (message, page))


class SlackError(Exception):
    def __init__(self, code: str, retry_after: int | None = None):
        super().__init__(code)
        self.retry_after = retry_after


class Slack:
    def __init__(self, token: str, transport: httpx.AsyncBaseTransport | None = None):
        self._http = httpx.AsyncClient(
            base_url="https://slack.com/api/", headers={"Authorization": f"Bearer {token}"}, timeout=15, transport=transport
        )

    async def aclose(self) -> None:
        await self._http.aclose()

    async def call(self, method: str, body: dict) -> dict:
        try:
            r = await self._http.post(method, json=body)
            if r.status_code == 429:
                raise SlackError("ratelimited", int(r.headers.get("retry-after", "60")))
            r.raise_for_status()
            data = r.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise SlackError(f"{type(exc).__name__}: {exc}"[:300]) from exc
        if not data.get("ok"):
            raise SlackError(data.get("error", "unknown error"))
        return data

    async def post(self, message: str, page: str | None) -> None:
        # plain_text blocks show exactly what was typed: no formatting, no links, and "@channel" alerts nobody.
        blocks = [{"type": "section", "text": {"type": "plain_text", "text": message, "emoji": False}}]
        if page:
            where = {"type": "plain_text", "text": f"Sent from {page}"[:300], "emoji": False}
            blocks.append({"type": "context", "elements": [where]})
        preview = message.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")[:150]
        body = {"channel": settings().slack_feedback_channel, "text": f"{SITE_NAME}: {preview}", "blocks": blocks,
                "unfurl_links": False, "unfurl_media": False}  # fmt: skip
        await self.call("chat.postMessage", body)


async def deliver(pool: AsyncConnectionPool, slack: Slack) -> int:
    """Sends what is waiting, oldest first. A failure is kept with its reason and tried again later."""
    sent = 0
    while True:
        async with pool.connection() as conn:
            row = await (
                await conn.execute(
                    """SELECT id, message, page, attempts FROM feedback WHERE sent_at IS NULL AND next_attempt_at <= now()
                       ORDER BY id LIMIT 1 FOR UPDATE SKIP LOCKED"""
                )
            ).fetchone()
            if not row:
                return sent
            try:
                await slack.post(row["message"], row["page"])
            except SlackError as exc:
                wait = exc.retry_after or min(60 * 2 ** row["attempts"], 3600)
                await conn.execute(
                    """UPDATE feedback SET attempts = attempts + 1, last_error = %s,
                         next_attempt_at = now() + make_interval(secs => %s) WHERE id = %s""",
                    (str(exc), wait, row["id"]),
                )
                log.warning("feedback %d not sent to Slack (%s), trying again in %d s", row["id"], exc, wait)
                return sent
            await conn.execute("UPDATE feedback SET sent_at = now(), last_error = NULL WHERE id = %s", (row["id"],))
            sent += 1
            log.info("feedback %d sent to Slack", row["id"])
