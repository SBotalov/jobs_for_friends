"""Searches that a signed-in person saved, and the daily Telegram message with new jobs for each of them."""

import logging
from collections.abc import Iterable
from datetime import UTC, datetime, timedelta
from html import escape
from typing import Any

from psycopg import AsyncConnection
from psycopg_pool import AsyncConnectionPool
from starlette.datastructures import QueryParams

from app import my_jobs
from app.bot import Bot, BotError, Unreachable
from app.core.config import SITE_NAME, settings
from app.normalize.gazetteer import REMOTE_ID, ZONES, Place
from app.search import query as sq
from app.search.backend import Meilisearch, SearchUnavailable
from app.search.documents import card
from app.search.query import New, SearchQuery

log = logging.getLogger(__name__)
MAX_SEARCHES = 30  # per person
MAX_NAME = 100
IN_MESSAGE = 10  # jobs written out in one message; Telegram allows 4,096 characters
SETTLING = timedelta(minutes=15)  # a job may take this long to reach the search index, so it's reported the next day

Search = dict[str, Any]  # a row of saved_search with its title


class TooMany(Exception):
    pass


def understand(query: str) -> tuple[SearchQuery, Place | None]:
    read = sq.read(QueryParams(query))
    return read, sq.place_by_slug(read.place) if read.place else None


def canonical(query: SearchQuery) -> str:
    return query.url().partition("?")[2]


def describe(query: SearchQuery, place: Place | None, companies: dict[str, str]) -> str:
    """'nurse in Berlin, Germany: Senior, Full-time'"""
    if place and place.id == REMOTE_ID:
        text = f"{query.q}, remote" if query.q else "Remote jobs"
    else:
        text = (query.q or "Jobs") + (f" in {sq.place_phrase(place)}" if place else "")
    if query.company:
        names = [companies.get(slug, slug) for slug in query.company]
        text += " at " + ", ".join(names[:3]) + (f" +{len(names) - 3}" if len(names) > 3 else "")
    filters = ((ZONES, query.zone), (sq.WORKPLACES, query.workplace), (sq.LEVELS, query.level), (sq.TYPES, query.type))
    chosen = [labels[value] for labels, values in filters for value in values]
    if query.posted:
        chosen.append(sq.POSTED[query.posted])
    if query.pay_min:
        chosen.append(f"from US${query.pay_min:,} a year")
    elif query.pay or query.sort == "pay":
        chosen.append("states pay")
    return text + (f": {', '.join(chosen)}" if chosen else "")


async def _with_titles(conn: AsyncConnection, rows: list[dict]) -> list[Search]:
    asked = [understand(r["query"]) for r in rows]
    slugs = list({slug for query, _ in asked for slug in query.company})
    names = await (await conn.execute("SELECT slug, name FROM company WHERE slug = ANY(%s)", (slugs,))).fetchall()
    companies = {r["slug"]: r["name"] for r in names}
    out = []
    for row, (query, place) in zip(rows, asked, strict=True):
        description = describe(query, place, companies)
        out.append(row | {"description": description, "title": row["name"] or description})
    return out


async def mine(conn: AsyncConnection, user_id: int) -> list[Search]:
    rows = await (await conn.execute(
        "SELECT * FROM saved_search WHERE user_id = %s ORDER BY created_at DESC, id DESC", (user_id,)
    )).fetchall()  # fmt: skip
    return await _with_titles(conn, rows)


async def get(conn: AsyncConnection, user_id: int, search_id: int) -> Search | None:
    rows = await (await conn.execute(
        "SELECT * FROM saved_search WHERE user_id = %s AND id = %s", (user_id, search_id)
    )).fetchall()  # fmt: skip
    return (await _with_titles(conn, rows) or [None])[0]


async def find(conn: AsyncConnection, user_id: int, query: SearchQuery) -> dict | None:
    return await (await conn.execute(
        "SELECT * FROM saved_search WHERE user_id = %s AND query = %s", (user_id, canonical(query))
    )).fetchone()  # fmt: skip


async def save(conn: AsyncConnection, user_id: int, query: SearchQuery) -> dict:
    """Saving the same search again changes nothing."""
    if already := await find(conn, user_id, query):
        return already
    n = (await (await conn.execute("SELECT count(*) AS n FROM saved_search WHERE user_id = %s", (user_id,))).fetchone())["n"]
    if n >= MAX_SEARCHES:
        raise TooMany
    await conn.execute(
        "INSERT INTO saved_search (user_id, query) VALUES (%s, %s) ON CONFLICT DO NOTHING", (user_id, canonical(query))
    )
    return await find(conn, user_id, query)


async def rename(conn: AsyncConnection, user_id: int, search_id: int, name: str) -> None:
    name = " ".join(name.replace("\x00", "").split())[:MAX_NAME] or None
    await conn.execute("UPDATE saved_search SET name = %s WHERE user_id = %s AND id = %s", (name, user_id, search_id))


async def delete(conn: AsyncConnection, user_id: int, search_id: int) -> None:
    await conn.execute("DELETE FROM saved_search WHERE user_id = %s AND id = %s", (user_id, search_id))


async def looked(conn: AsyncConnection, search_id: int) -> None:
    await conn.execute("UPDATE saved_search SET seen_at = now() WHERE id = %s", (search_id,))


async def switch_alert(conn: AsyncConnection, user_id: int, search_id: int, on: bool) -> bool:
    """The first message comes a day from now, so at a time of day that suits them. After a break, it looks back one day."""
    cur = await conn.execute(
        """UPDATE saved_search SET alert_at = CASE WHEN %(on)s THEN now() + interval '1 day' END,
             alerted_until = CASE WHEN %(on)s THEN COALESCE(GREATEST(alerted_until, now() - interval '1 day'), now())
                                  ELSE alerted_until END
           WHERE user_id = %(user)s AND id = %(id)s""", {"on": on, "user": user_id, "id": search_id}
    )  # fmt: skip
    return cur.rowcount > 0


async def set_reachable(conn: AsyncConnection, user_id: int, reachable: bool) -> None:
    """Someone the bot can't write to gets no alerts until they turn them on again."""
    await conn.execute("UPDATE app_user SET unreachable_at = CASE WHEN NOT %s THEN now() END WHERE id = %s", (reachable, user_id))
    if not reachable:
        await conn.execute("UPDATE saved_search SET alert_at = NULL WHERE user_id = %s", (user_id,))


async def new_jobs(search: Meilisearch, wanted: list[tuple[Search, int]], left_out: Iterable[int]) -> list[New]:
    """For each saved search, the cards that appeared after a moment (in seconds). A place we no longer know finds nothing,
    because without it the search would be for the whole world."""
    asked = [(*understand(s["query"]), since) for s, since in wanted]
    known = [a for a in asked if a[1] or not a[0].place]
    found = iter(await sq.new_jobs(search, known, left_out))
    out = []
    for query, place, _ in asked:
        new = next(found) if place or not query.place else New([])
        out.append(New([card(hit, place, query.zone) for hit in new.cards], new.more))
    return out


# ---------- messages


def switch_button(search_id: int, on: bool) -> dict[str, str]:
    return {"text": "Turn off this alert" if on else "Turn it on again", "callback_data": f"{'off' if on else 'on'}:{search_id}"}


def new_jobs_path(search_id: int, since: int) -> str:
    return f"/searches/{search_id}?since={since}"


def _short(text: str, limit: int) -> str:
    return escape(text if len(text) <= limit else text[: limit - 1].rstrip() + "…")


def message(search: Search, new: New, since: int) -> tuple[str, list[list[dict[str, str]]]]:
    lines = [f"<b>{_short(search['title'], 200)}</b>", f"{new.count} new {'job' if new.count == '1' else 'jobs'}", ""]
    for c in new.cards[:IN_MESSAGE]:
        link = f'<a href="{escape(c["main"]["url"])}">{_short(c["main"]["title"], 120)}</a>'
        facts = [_short(c["company_name"], 60), _short(" · ".join(c["locations"][:2]), 80), _short(c["salary_display"] or "", 60)]
        lines.append("• " + ", ".join([link, *filter(None, facts)]))
    label = f"See all {new.count}" if len(new.cards) > IN_MESSAGE else f"Open in {SITE_NAME}"
    address = f"https://{settings().site_host}{new_jobs_path(search['id'], since)}"
    return "\n".join(lines), [[{"text": label, "url": address}], [switch_button(search["id"], on=True)]]


async def confirm(bot: Bot, telegram_id: int, search: Search) -> None:
    """Sent when someone turns an alert on. It also shows whether the bot can write to them at all."""
    await bot.send(
        telegram_id,
        f"Alerts are on for <b>{_short(search['title'], 200)}</b>.\n\n"
        "Once a day, around this time, you get the jobs that are new. When there are none, you get no message.",
        [[switch_button(search["id"], on=True)]],
    )


async def send_alerts(pool: AsyncConnectionPool, bot: Bot, search: Meilisearch) -> int:
    """Sends the messages that are due. What goes wrong is tried again: in a minute, or tomorrow if Telegram refused."""
    sent = 0
    while True:
        async with pool.connection() as conn:
            due = await (await conn.execute(
                """SELECT s.*, u.telegram_id FROM saved_search s JOIN app_user u ON u.id = s.user_id
                   WHERE s.alert_at <= now() ORDER BY s.alert_at LIMIT 1 FOR UPDATE OF s SKIP LOCKED"""
            )).fetchone()  # fmt: skip
            if not due:
                return sent
            behind = await (await conn.execute(
                "SELECT 1 FROM search_outbox WHERE enqueued_at < now() - %s LIMIT 1", (SETTLING,)
            )).fetchone()  # fmt: skip
            if behind:
                log.info("alerts wait until the search index has caught up")
                return sent
            [saved] = await _with_titles(conn, [due])
            since, until = int(due["alerted_until"].timestamp()), datetime.now(UTC) - SETTLING
            marked = await my_jobs.marks(conn, due["user_id"])  # what they saved, applied to or hid isn't news
            try:
                [new] = await new_jobs(search, [(saved, since)], marked)
                new = New([c for c in new.cards if c["appeared"] <= until.timestamp()], new.more)
                if new.cards:
                    await bot.send(due["telegram_id"], *message(saved, new, since))
                    sent += 1
            except Unreachable as exc:
                log.info("alerts of account %d are off: %s", due["user_id"], exc)
                await set_reachable(conn, due["user_id"], False)
                continue
            except (BotError, SearchUnavailable) as exc:
                log.warning("alert %d not sent: %s", due["id"], exc)
                if not getattr(exc, "refused", False):
                    return sent
                until = due["alerted_until"]  # tomorrow's message has these jobs too
            await conn.execute(
                """UPDATE saved_search SET alerted_until = GREATEST(alerted_until, %s),
                     alert_at = alert_at + interval '1 day' * GREATEST(1, ceil(extract(epoch FROM now() - alert_at) / 86400))
                   WHERE id = %s""", (until, due["id"])
            )  # fmt: skip


async def answer(pool: AsyncConnectionPool, bot: Bot, update: dict[str, Any]) -> None:
    """A button under a message, or something that someone wrote to the bot."""
    if pressed := update.get("callback_query"):
        action, _, search_id = str(pressed.get("data")).partition(":")
        on, done = action == "on", False
        if action in ("on", "off") and search_id.isascii() and search_id.isdigit() and len(search_id) < 19:
            async with pool.connection() as conn:
                owner = await _account(conn, pressed["from"]["id"])
                done = owner is not None and await switch_alert(conn, owner, int(search_id), on)
                if done:
                    await set_reachable(conn, owner, True)
        said = ("This alert is on again." if on else "This alert is off.") if done else "This search no longer exists."
        await bot.call("answerCallbackQuery", callback_query_id=pressed["id"], text=said)
        if done and (shown := pressed.get("message")):
            links = [row for row in shown.get("reply_markup", {}).get("inline_keyboard", []) if "url" in row[0]]
            await bot.call("editMessageReplyMarkup", chat_id=shown["chat"]["id"], message_id=shown["message_id"],
                           reply_markup={"inline_keyboard": [*links, [switch_button(int(search_id), on)]]})  # fmt: skip
        return
    written = update.get("message") or {}
    if written.get("chat", {}).get("type") != "private":
        return
    page = f"https://{settings().site_host}/my-searches"
    if str(written.get("text")).split()[:1] == ["/stop"]:
        async with pool.connection() as conn:
            if (owner := await _account(conn, written["chat"]["id"])) is not None:
                await conn.execute("UPDATE saved_search SET alert_at = NULL WHERE user_id = %s", (owner,))
        text = f"All your alerts are off. You can turn them on again under My searches: {page}"
    else:
        text = f"I send new jobs from {SITE_NAME}, once a day. Save a search and turn on its alert here: {page}"
        text += "\n\n/stop turns all alerts off."
    await bot.send(written["chat"]["id"], text)


async def listen(pool: AsyncConnectionPool, bot: Bot) -> None:
    try:
        async for update in bot.updates():
            try:
                await answer(pool, bot, update)
            except BotError as exc:
                log.warning("the bot couldn't answer: %s", exc)
    except BotError as exc:
        log.warning("the bot can't hear anyone, trying again in a minute: %s", exc)


async def _account(conn: AsyncConnection, telegram_id: int) -> int | None:
    row = await (await conn.execute("SELECT id FROM app_user WHERE telegram_id = %s", (telegram_id,))).fetchone()
    return row["id"] if row else None
