"""aggctl: setup and operations from the command line."""

import argparse
import asyncio
import getpass
import json
import logging
import re
import sys
from datetime import timedelta
from pathlib import Path

from app.bot import Bot, BotError
from app.catalog.companies import AGENCY, free_slug
from app.catalog.schedule import CURRENT_INTERVAL, set_interval
from app.core.config import SITE_NAME, save_setting, settings
from app.core.db import make_pool
from app.feedback import Slack, SlackError
from app.ingestion import crawl, housekeeping
from app.ingestion.adapters import ADAPTERS
from app.ingestion.http import PoliteClient
from app.ingestion.rates import latest_rates, update_rates
from app.ingestion.reconcile import set_hidden, take_down
from app.normalize.gazetteer import REGIONS, gazetteer
from app.normalize.job import NORMALIZER_VERSION
from app.search.backend import Meilisearch
from app.search.sync import drain, rebuild

SOURCES = {  # public job-board APIs and feeds, and what their owners say about them (01 §2.1)
    "greenhouse": ("Greenhouse", "https://developers.greenhouse.io/job-board.html"),
    "lever": ("Lever", "https://github.com/lever/postings-api"),
    "ashby": ("Ashby", "https://developers.ashbyhq.com/docs/public-job-posting-api"),
    "bamboohr": ("BambooHR", "https://www.bamboohr.com/legal/terms-of-service"),  # not documented; see the adapter
    "rippling": ("Rippling", "https://www.rippling.com/legal"),  # not documented; see the adapter
    "workable": ("Workable", "https://help.workable.com/hc/en-us/articles/4420464031767"),
}


async def seed(_: argparse.Namespace) -> None:
    """Reference data: sources, places, exchange rates."""
    gaz = gazetteer()
    async with make_pool() as pool:
        async with pool.connection() as conn:
            await housekeeping.ensure_partitions(conn)
            await add_sources(conn)
            order = {"region": 0, "country": 1, "admin1": 2, "city": 3}
            places = sorted(gaz.by_id.values(), key=lambda p: order[p.kind])  # parents first
            await conn.execute("CREATE TEMP TABLE new_place (LIKE place) ON COMMIT DROP")
            async with conn.cursor().copy(
                "COPY new_place (id, kind, name, ascii_name, slug, country_code, admin1_code, parent_id, lat, lon, population,"
                " timezone) FROM STDIN"
            ) as copy:
                for p in places:
                    await copy.write_row((p.id, p.kind, p.name, p.ascii_name, p.slug, p.country, p.admin1, p.parent_id,
                                          p.lat, p.lon, p.population, p.timezone))  # fmt: skip
            await conn.execute("UPDATE place SET slug = id::text")  # so that two places can swap slugs
            await conn.execute(
                """INSERT INTO place SELECT * FROM new_place ON CONFLICT (id) DO UPDATE SET name = EXCLUDED.name,
                     ascii_name = EXCLUDED.ascii_name, slug = EXCLUDED.slug, parent_id = EXCLUDED.parent_id,
                     population = EXCLUDED.population"""
            )
            await conn.execute("DELETE FROM place_member")  # which countries are in which zone or region
            for rid, _, members in REGIONS.values():
                for code in members:
                    await conn.execute("INSERT INTO place_member VALUES (%s, %s) ON CONFLICT DO NOTHING",
                                       (rid, gaz.countries[code].id))  # fmt: skip
        client = PoliteClient(pool)
        day = await update_rates(pool, client)
        await client.aclose()
    search = Meilisearch()
    await search.configure()
    await search.aclose()
    print(f"seeded {len(SOURCES)} sources, {len(gaz.by_id):,} places, exchange rates of {day}")


async def add_sources(conn) -> None:
    for sid, (name, terms) in SOURCES.items():
        kind = "ats_feed" if ADAPTERS[sid].is_feed else "ats_api"
        await conn.execute(
            """INSERT INTO source (id, name, kind, legal_tier, enabled, default_delay_ms, terms_url)
               VALUES (%s, %s, %s, %s, true, %s, %s) ON CONFLICT (id) DO NOTHING""",
            (sid, name, kind, ADAPTERS[sid].legal_tier, ADAPTERS[sid].delay_ms, terms),
        )


async def add_boards(conn, boards: list[tuple[str, str]], via: str, spread: timedelta = timedelta(0)) -> int:
    """`spread`: the time over which the new boards get their first check. Without it, all of them are due at once."""
    added = 0
    await add_sources(conn)
    for i, (source, key) in enumerate(boards):
        adapter = ADAPTERS[source]
        known = "SELECT 1 FROM crawl_target WHERE source_id = %s AND external_key = %s"  # in any state, opted out too
        if await (await conn.execute(known, (source, key))).fetchone():
            continue
        url = adapter.listing_url(key)
        host = url.split("/")[2]
        guess = key.replace("-", " ").replace("_", " ").title()  # replaced by the real name on the first crawl
        await conn.execute("INSERT INTO crawl_host (host) VALUES (%s) ON CONFLICT DO NOTHING", (host,))
        company = None  # a feed's employers get their own when it's read
        if not adapter.is_feed:
            company = (await (await conn.execute(
                "INSERT INTO company (slug, name, is_agency) VALUES (%s, %s, %s) RETURNING id",
                (await free_slug(conn, guess), guess, bool(AGENCY.search(guess))),
            )).fetchone())["id"]  # fmt: skip
        await conn.execute(
            """INSERT INTO crawl_target (company_id, source_id, external_key, endpoint_url, host, status, tier, min_interval,
                 adapter_config, discovered_via, next_crawl_at) VALUES (%s, %s, %s, %s, %s, 'active', 1, """
            + CURRENT_INTERVAL
            + ", %s, %s, now() + %s)",
            (
                company,
                source,
                key,
                url,
                host,
                "{}" if adapter.is_feed else '{"name_pending": true}',
                via,
                spread * i / len(boards),
            ),
        )
        added += 1
    return added


async def add(args: argparse.Namespace) -> None:
    boards = []
    lines = args.boards or [x for x in Path(args.file).read_text().splitlines() if x.strip() and not x.startswith("#")]
    for item in lines:
        source, _, key = item.strip().partition(":")
        if source not in ADAPTERS or not key:
            sys.exit(f"expected source:board with source one of {', '.join(ADAPTERS)}, got {item!r}")
        if ADAPTERS[source].is_feed and key != "all":
            sys.exit(f"{source} is one file with every employer: add {source}:all")
        boards.append((source, key))
    async with make_pool() as pool, pool.connection() as conn:
        print(f"added {await add_boards(conn, boards, 'manual', timedelta(hours=args.spread))} boards")


async def remove(args: argparse.Namespace) -> None:
    """Stops checking a board and takes its jobs off the site, for example when the company asks."""
    source, _, key = args.board.partition(":")
    async with make_pool() as pool:
        async with pool.connection() as conn:
            row = await (await conn.execute(
                "SELECT id FROM crawl_target WHERE source_id = %s AND external_key = %s", (source, key)
            )).fetchone()  # fmt: skip
            if not row:
                sys.exit(f"no board {args.board}")
            fed = await (await conn.execute("SELECT id FROM crawl_target WHERE feed_id = %s", (row["id"],))).fetchall()
            status = "opted_out" if args.opt_out else "paused"
            n = sum([await take_down(conn, r["id"], status, args.reason) for r in [row, *fed]])
        search = Meilisearch()
        await drain(pool, search)
        await search.aclose()
    print(f"{args.board}: removed {n} jobs")


async def switch_source(args: argparse.Namespace) -> None:
    """Off: no more requests to this system, and its jobs leave the site. On: its boards are checked again."""
    async with make_pool() as pool:
        async with pool.connection() as conn:
            cur = await conn.execute("UPDATE source SET enabled = %s WHERE id = %s", (args.state == "on", args.source))
            if not cur.rowcount:
                sys.exit(f"no source {args.source}")
            if args.state == "on":
                await conn.execute(
                    "UPDATE crawl_target SET next_crawl_at = now() WHERE source_id = %s AND status = 'active'", (args.source,)
                )
        if args.state == "on":
            print(f"{args.source} is on; its jobs come back as their boards are checked")
            return
        busy = "SELECT 1 FROM crawl_target WHERE source_id = %s AND lease_owner IS NOT NULL AND lease_expires_at > now() LIMIT 1"
        for _ in range(60):  # a check that is still running would show its board's jobs again
            async with pool.connection() as conn:
                if not await (await conn.execute(busy, (args.source,))).fetchone():
                    break
            await asyncio.sleep(1)
        async with pool.connection() as conn:
            rows = await (await conn.execute("SELECT id FROM crawl_target WHERE source_id = %s", (args.source,))).fetchall()
            n = await set_hidden(conn, [r["id"] for r in rows], True)
        search = Meilisearch()
        await drain(pool, search)
        await search.aclose()
    print(f"{args.source} is off: no more requests, and {n:,} jobs are hidden")


async def import_seeds(args: argparse.Namespace) -> None:
    """Company lists from job-board-aggregator: CC BY-NC 4.0, for private use only (ADR-0016)."""
    boards: list[tuple[str, str]] = []
    per_source = args.limit // sum(not a.is_feed for a in ADAPTERS.values()) if args.limit else None
    for source in (a.source_id for a in ADAPTERS.values() if not a.is_feed):
        path = Path(args.folder) / f"{source}_companies.json"
        if not path.exists():
            print(f"no list for {source}")
            continue
        boards += [(source, k) for k in json.loads(path.read_text())[:per_source]]
    async with make_pool() as pool, pool.connection() as conn:
        added = await add_boards(conn, boards, "seed_list")
        print(f"added {added} boards; start the worker to crawl them")


async def crawl_now(args: argparse.Namespace) -> None:
    """Crawls every due board once, then updates search."""
    async with make_pool(max_size=16) as pool:
        if args.all:
            async with pool.connection() as conn:
                await conn.execute(
                    "UPDATE crawl_target SET next_crawl_at = now() WHERE status = 'active' AND lease_owner IS NULL"
                )
        client, search, rates = PoliteClient(pool), Meilisearch(), await latest_rates(pool)
        outcomes: dict[str, int] = {}
        try:
            while targets := await crawl.claim(pool, 12, "cli"):
                for outcome in await asyncio.gather(*(crawl.crawl(pool, client, t, rates) for t in targets)):
                    outcomes[outcome] = outcomes.get(outcome, 0) + 1
                await drain(pool, search)
        except crawl.ContactMissing as exc:
            sys.exit(str(exc))
        finally:
            await client.aclose()
            await search.aclose()
        print("outcomes:", outcomes or "nothing was due")


async def schedule(args: argparse.Namespace) -> None:
    if not 1 <= args.hours <= 20:  # unchecked boards are hidden after 22 hours
        sys.exit("choose between 1 and 20 hours")
    async with make_pool() as pool, pool.connection() as conn:
        n = await set_interval(conn, args.hours)
        row = await (
            await conn.execute("SELECT min(next_crawl_at) AS t FROM crawl_target WHERE status = 'active' AND feed_id IS NULL")
        ).fetchone()
    print(f"{n:,} boards are now checked every {args.hours} hours; the next check is at {row['t'].astimezone():%H:%M on %d %b}")


async def replay(args: argparse.Namespace) -> None:
    async with make_pool() as pool:
        rates, search = await latest_rates(pool), Meilisearch()
        async with pool.connection() as conn:
            rows = await (
                await conn.execute(
                    """SELECT t.id, t.external_key FROM crawl_target t WHERE %s OR EXISTS (
                         SELECT 1 FROM job_posting j WHERE j.target_id = t.id AND j.status = 'active' AND j.normalizer_version < %s)
                       ORDER BY t.id""",
                    (args.all, NORMALIZER_VERSION),
                )
            ).fetchall()
        done = 0
        for r in rows:
            if result := await crawl.replay(pool, r["id"], rates):
                done += 1
                print(r["external_key"], result)
        await drain(pool, search)
        await search.aclose()
        print(f"re-processed {done} saved responses")


async def slack(_: argparse.Namespace) -> None:
    """Asks for the bot token, checks it, posts a test message, and saves the token in .env."""
    channel = settings().slack_feedback_channel
    if not channel:
        sys.exit(
            "Put the channel's ID in .env first, as SLACK_FEEDBACK_CHANNEL. In Slack: open the channel's details, at the bottom."
        )
    print(f"This posts one test message to Slack channel {channel} and saves the token in .env.")
    token = getpass.getpass("Paste the Bot User OAuth Token (starts with xoxb-; it stays invisible): ").strip()
    if not token.startswith("xoxb-"):
        sys.exit("That isn't a bot token. Nothing was saved.")
    client = Slack(token)
    try:
        who = await client.call("auth.test", {})
        await client.post(f"{SITE_NAME} is connected. Feedback from the site will appear here.", None)
    except SlackError as exc:
        hints = {
            "invalid_auth": "Slack doesn't accept this token.",
            "missing_scope": "The app needs the chat:write and chat:write.public permissions; reinstall it after adding them.",
            "not_in_channel": "Type /invite @Jobs for friends in the channel, or add the chat:write.public permission.",
            "channel_not_found": "The channel isn't in this workspace. Was the app installed in another one?",
        }
        sys.exit(f"Slack said: {exc}. {hints.get(str(exc), '')} Nothing was saved.")
    finally:
        await client.aclose()
    save_setting("SLACK_BOT_TOKEN", token)
    print(f"Connected to {who.get('team')}. The test message is in the channel.")


async def alerts(_: argparse.Namespace) -> None:
    """Asks for the Telegram bot's token, checks it, and saves it in .env."""
    if not settings().has_telegram:
        sys.exit("Alerts go to people who sign in with Telegram. Run ./dev telegram first.")
    print("@BotFather sent you the token when you created the bot. To see it again, send him /mybots and choose API Token.")
    token = getpass.getpass("Paste the bot's token (such as 123456:ABC...; it stays invisible): ").strip()
    if not re.fullmatch(r"\d+:[\w-]{30,}", token, re.ASCII):
        sys.exit("That isn't a bot token. Nothing was saved. The Client Secret is something else.")
    bot = Bot(token)
    try:
        me = await bot.call("getMe")
        if token.partition(":")[0] != settings().telegram_client_id:
            print(f"This is @{me['username']}. People sign in with a bot whose ID is {settings().telegram_client_id}, and only")
            if input("that one may write to them. Use this one anyway? [y/N] ").strip().lower() != "y":
                sys.exit("Nothing was saved.")
        if (await bot.call("getWebhookInfo")).get("url"):
            sys.exit(
                "This bot already reports to another program (it has a webhook), so it can't be used here. Nothing was saved."
            )
        await bot.call("setMyCommands", commands=[{"command": "stop", "description": "Turn off all alerts"}])
    except BotError as exc:
        sys.exit(f"Telegram said: {exc}. Nothing was saved.")
    finally:
        await bot.aclose()
    save_setting("TELEGRAM_BOT_TOKEN", token)
    print(f"Connected to @{me['username']}.")


async def feedback(_: argparse.Namespace) -> None:
    async with make_pool() as pool, pool.connection() as conn:
        rows = await (await conn.execute("SELECT * FROM feedback ORDER BY id DESC LIMIT 50")).fetchall()
    for r in rows:
        state = "sent to Slack" if r["sent_at"] else f"waiting ({r['last_error'] or 'not tried yet'})"
        print(
            f"\n{r['created_at'].astimezone():%d %b %H:%M}  {r['page'] or ''}  [{state}]\n  " + r["message"].replace("\n", "\n  ")
        )
    if not rows:
        print("no feedback yet")


async def reindex(_: argparse.Namespace) -> None:
    async with make_pool() as pool:
        search = Meilisearch()
        await rebuild(pool, search)  # a running worker helps, so the number comes from the index
        print(f"the search index has {await search.count():,} cards")
        await search.aclose()


async def status(_: argparse.Namespace) -> None:
    async with make_pool() as pool, pool.connection() as conn:

        async def show(title: str, sql: str) -> None:
            print(f"\n{title}")
            for r in await (await conn.execute(sql)).fetchall():
                print("  " + "  ".join(f"{k}={v}" for k, v in r.items()))

        await show(
            "Boards",
            """SELECT source_id, status::text, status_reason, count(*) AS boards, sum(active_job_count) AS jobs,
                                  max(now() - last_success_at)::interval(0)::text AS oldest_check
                                FROM crawl_target GROUP BY 1, 2, 3 ORDER BY 1, 2""",
        )
        await show("Jobs", """SELECT status::text, count(*) FROM job_posting GROUP BY 1 ORDER BY 2 DESC""")
        await show(
            "Crawls in the last 24 hours",
            """SELECT outcome::text, count(*) AS runs, sum(requests) AS requests,
                     pg_size_pretty(sum(bytes_received)) AS received, sum(jobs_new) AS new, sum(jobs_expired) AS expired
                   FROM crawl_run WHERE started_at > now() - interval '1 day' GROUP BY 1 ORDER BY 2 DESC""",
        )
        await show("Open errors", """SELECT stage, error_class, count(*) AS jobs, left(min(message), 120) AS example
                                     FROM ingest_error WHERE resolved_at IS NULL GROUP BY 1, 2 ORDER BY 3 DESC LIMIT 10""")  # fmt: skip


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    parser = argparse.ArgumentParser(prog="aggctl", description=__doc__)
    sub = parser.add_subparsers(required=True)

    def command(name: str, fn, text: str) -> argparse.ArgumentParser:
        p = sub.add_parser(name, help=text)
        p.set_defaults(fn=fn)
        return p

    command("seed", seed, "load sources, places and exchange rates")
    p = command("add", add, "add boards, e.g. greenhouse:stripe lever:palantir")
    p.add_argument("boards", nargs="*")
    p.add_argument("--file", help="one source:board per line")
    p.add_argument(
        "--spread", type=float, default=0, metavar="HOURS", help="spread the first checks of a long list over this time"
    )
    p = command("remove", remove, "stop checking a board and take its jobs off the site")
    p.add_argument("board", help="source:board")
    p.add_argument("--reason", required=True)
    p.add_argument("--opt-out", action="store_true", help="the company asked for it; keeps the board out for good")
    p = command("source", switch_source, "turn a whole system on or off; off also hides its jobs")
    p.add_argument("source", choices=sorted(SOURCES))
    p.add_argument("state", choices=["on", "off"])
    p = command("import-seeds", import_seeds, "add boards from a folder of *_companies.json lists")
    p.add_argument("folder")
    p.add_argument("--limit", type=int, help="total number of boards, split evenly between the sources")
    p = command("crawl", crawl_now, "crawl every due board once")
    p.add_argument("--all", action="store_true", help="also boards that aren't due yet")
    p = command("schedule", schedule, "how often every board is checked")
    p.add_argument("hours", type=int)
    p = command("replay", replay, "re-process the saved responses after changing a rule")
    p.add_argument("--all", action="store_true", help="also boards already processed with the current rules")
    command("feedback", feedback, "the latest feedback, and whether it reached Slack")
    command("slack", slack, "connect feedback to Slack (use ./dev slack, which also restarts the worker)")
    command("alerts", alerts, "connect the Telegram bot for job alerts (use ./dev alerts, which also restarts the site)")
    command("reindex", reindex, "rebuild the search index from Postgres")
    command("status", status, "boards, jobs, crawls and errors")
    args = parser.parse_args()
    asyncio.run(args.fn(args))


if __name__ == "__main__":
    main()
