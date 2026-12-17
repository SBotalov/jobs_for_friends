"""Database tests run against `jobs_test` and a separate search index. Run them with ./dev test."""

import json
import os
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path

os.environ["PG_DATABASE"] = "jobs_test"
os.environ["JOBS_INDEX"] = "jobs_test"
os.environ["CRAWLER_CONTACT"] = ""
os.environ["ALLOW_NO_CONTACT"] = "false"
os.environ["SLACK_BOT_TOKEN"] = ""  # tests never talk to Slack
os.environ["SLACK_FEEDBACK_CHANNEL"] = "C0123456789"
os.environ["TELEGRAM_CLIENT_ID"] = os.environ["TELEGRAM_CLIENT_SECRET"] = os.environ["TELEGRAM_BOT_TOKEN"] = ""  # nor to Telegram
os.environ["ADMIN_TELEGRAM_ID"] = ""
os.environ["BACKUP_REPO"] = os.environ["BACKUP_TOKEN"] = os.environ["BACKUP_KEY"] = ""  # nor to GitHub

import pytest
from alembic import command
from alembic.config import Config

from app.core.config import ROOT, settings
from app.core.db import make_pool
from app.ingestion.housekeeping import ensure_partitions
from app.ingestion.models import Listing, RawLocation, SourceJob
from app.normalize.gazetteer import gazetteer
from app.normalize.job import Rates

RATES = Rates(date(2026, 12, 15), {"EUR": Decimal(1), "USD": Decimal("1.0733"), "GBP": Decimal("0.83685")})


def fixture(name: str):
    return json.loads((Path(__file__).parent / "fixtures" / f"{name}.json").read_text())


def job(ext: str, title: str = "Backend Engineer", place: str = "Berlin, Germany", **kw) -> SourceJob:
    return SourceJob(external_id=ext, source_url=f"https://example.com/jobs/{ext}", title=title,
                     locations=[RawLocation(text=place)] if place else [], posted_at=datetime(2026, 12, 1, tzinfo=UTC), **kw)  # fmt: skip


def listing(*jobs: SourceJob, complete: bool = True) -> Listing:
    return Listing(list(jobs), complete)


@pytest.fixture(scope="session")
def migrated():
    assert settings().pg_database == "jobs_test"
    command.upgrade(Config(str(ROOT / "alembic.ini")), "head")


@pytest.fixture
async def pool(migrated):
    async with make_pool() as pool:
        async with pool.connection() as conn:
            await conn.execute(
                """TRUNCATE source, company, crawl_host, crawl_target, crawl_run, dedup_cluster, job_posting, job_posting_location,
                     job_salary, job_event, search_outbox, ingest_error, fx_rate, feedback, app_user CASCADE"""
            )
            await conn.execute(  # cards and postings never have the same number by chance
                """SELECT setval(pg_get_serial_sequence('dedup_cluster', 'id'),
                                 nextval(pg_get_serial_sequence('job_posting', 'id')) + 1000000)"""
            )
            await ensure_partitions(conn)
            gaz, wanted = gazetteer(), {}
            for slug in ("berlin-de", "munich-de", "london-gb", "paris-fr", "new-york-ny-us", "emea", "remote", "dubai-ae"):
                p = next(p for p in gaz.by_id.values() if p.slug == slug)
                while p:
                    wanted[p.id] = p
                    p = gaz.by_id.get(p.parent_id) if p.parent_id else None
            for p in sorted(wanted.values(), key=lambda p: ["region", "country", "admin1", "city"].index(p.kind)):
                await conn.execute(
                    """INSERT INTO place (id, kind, name, ascii_name, slug, country_code, parent_id)
                       VALUES (%s, %s, %s, %s, %s, %s, %s) ON CONFLICT DO NOTHING""",
                    (p.id, p.kind, p.name, p.ascii_name, p.slug, p.country, p.parent_id),
                )
            for sid in ("greenhouse", "lever", "ashby"):
                await conn.execute(
                    """INSERT INTO source (id, name, kind, legal_tier, enabled, default_delay_ms)
                       VALUES (%s, %s, 'ats_api', 't0_documented', true, 1000)""", (sid, sid.title())
                )  # fmt: skip
        yield pool


@pytest.fixture
async def board(pool):
    """A fresh Greenhouse board called Acme."""
    from app.cli import add_boards

    async with pool.connection() as conn:
        await add_boards(conn, [("greenhouse", "acme")], "manual")
        row = await (await conn.execute("SELECT id FROM crawl_target")).fetchone()
    return row["id"]
