"""The background process: crawls due boards, keeps search in step, and does periodic upkeep."""

import asyncio
import contextlib
import logging
import os
import signal
import socket
from datetime import UTC, date, datetime

from app import my_searches
from app.bot import Bot
from app.core.config import settings
from app.core.db import make_pool
from app.feedback import Slack, deliver
from app.ingestion import crawl, housekeeping
from app.ingestion.adapters import ADAPTERS
from app.ingestion.http import FetchError, PoliteClient
from app.ingestion.rates import latest_rates, update_rates
from app.search.backend import Meilisearch, SearchUnavailable
from app.search.sync import drain

log = logging.getLogger("worker")
MAX_PER_SOURCE = 8  # each source is one slow host, so more would only queue; a shared limit lets one starve the others
WORKER_ID = f"{socket.gethostname()}:{os.getpid()}"


async def every(seconds: float, stop: asyncio.Event, what: str, job) -> None:
    """Runs `job` until stopped. A failure is logged and tried again next time."""
    while not stop.is_set():
        try:
            await job()
        except crawl.ContactMissing as exc:
            log.error("crawling is paused: %s", exc)
            await _sleep(stop, 60)
        except Exception:
            log.exception("%s failed", what)
        await _sleep(stop, seconds)


async def _sleep(stop: asyncio.Event, seconds: float) -> None:
    with contextlib.suppress(TimeoutError):
        await asyncio.wait_for(stop.wait(), seconds)


async def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    stop = asyncio.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        asyncio.get_running_loop().add_signal_handler(sig, stop.set)

    async with make_pool(max_size=16) as pool:
        client, search = PoliteClient(pool), Meilisearch()
        await housekeeping.run(pool)
        rates_day: date | None = None
        running: dict[asyncio.Task, str] = {}

        async def schedule() -> None:
            rates = await latest_rates(pool)
            for source in ADAPTERS:
                free = MAX_PER_SOURCE - sum(s == source for s in running.values())
                if free <= 0:
                    continue
                for target in await crawl.claim(pool, free, WORKER_ID, source):
                    task = asyncio.create_task(crawl.crawl(pool, client, target, rates, WORKER_ID))
                    running[task] = source
                    task.add_done_callback(_finished)

        def _finished(task: asyncio.Task) -> None:
            running.pop(task, None)
            if not task.cancelled() and task.exception():  # the lease runs out and the board is tried again
                log.error("crawl crashed", exc_info=task.exception())

        async def upkeep() -> None:
            nonlocal rates_day
            await housekeeping.run(pool)
            today = datetime.now(UTC).date()
            if rates_day != today:
                try:
                    await update_rates(pool, client)
                    rates_day = today
                except FetchError as exc:
                    log.warning("exchange rates not updated: %s", exc)

        async def sync() -> None:
            try:
                await drain(pool, search)
            except SearchUnavailable as exc:
                log.warning("search index not updated, will retry: %s", exc)

        ready = settings().slack_bot_token and settings().slack_feedback_channel
        slack = Slack(settings().slack_bot_token) if ready else None
        if not slack:
            log.warning("feedback is stored but not sent: Slack isn't connected yet (./dev slack)")

        async def feedback() -> None:
            if slack:
                await deliver(pool, slack)

        bot = Bot(settings().telegram_bot_token) if settings().has_alerts else None
        if not bot:
            log.warning("job alerts are off: the bot's token isn't set yet (./dev alerts)")

        await search.configure()
        log.info("worker started")
        async with asyncio.TaskGroup() as tg:
            tg.create_task(every(2, stop, "scheduler", schedule))
            tg.create_task(every(5, stop, "search sync", sync))
            tg.create_task(every(600, stop, "housekeeping", upkeep))
            tg.create_task(every(5, stop, "feedback", feedback))
            if bot:
                tg.create_task(every(60, stop, "alerts", lambda: my_searches.send_alerts(pool, bot, search)))
                tg.create_task(every(1, stop, "bot", lambda: my_searches.listen(pool, bot)))
        if running:
            log.info("finishing %d crawls", len(running))
            _, unfinished = await asyncio.wait(running, timeout=15)
            for task in unfinished:
                task.cancel()
            await asyncio.gather(*unfinished, return_exceptions=True)
            await crawl.release(pool, WORKER_ID)
        await client.aclose()
        await search.aclose()
        for optional in (slack, bot):
            if optional:
                await optional.aclose()
    log.info("worker stopped")


if __name__ == "__main__":
    asyncio.run(main())
