import re
from datetime import date
from decimal import Decimal

from psycopg_pool import AsyncConnectionPool

from app.ingestion.http import PoliteClient
from app.normalize.job import Rates

ECB_DAILY = "https://www.ecb.europa.eu/stats/eurofxref/eurofxref-daily.xml"


def parse_ecb(xml: str) -> tuple[date, dict[str, Decimal]]:
    day = re.search(r"<Cube time=['\"](\d{4}-\d\d-\d\d)['\"]", xml)
    rates = re.findall(r"currency=['\"]([A-Z]{3})['\"] rate=['\"]([\d.]+)['\"]", xml)
    if not day or len(rates) < 20:
        raise ValueError("unexpected ECB response")
    return date.fromisoformat(day[1]), {c: Decimal(r) for c, r in rates} | {"EUR": Decimal(1)}


async def update_rates(pool: AsyncConnectionPool, client: PoliteClient) -> date:
    r = await client.get(ECB_DAILY, delay_ms=1000, accept="application/xml")
    day, rates = parse_ecb(r.body.decode())
    async with pool.connection() as conn, conn.cursor() as cur:
        await cur.executemany(
            "INSERT INTO fx_rate (rate_date, currency, per_eur) VALUES (%s, %s, %s) ON CONFLICT DO NOTHING",
            [(day, c, v) for c, v in rates.items()],
        )
    return day


async def latest_rates(pool: AsyncConnectionPool) -> Rates:
    async with pool.connection() as conn:
        rows = await (await conn.execute(
            "SELECT rate_date, currency, per_eur FROM fx_rate WHERE rate_date = (SELECT max(rate_date) FROM fx_rate)"
        )).fetchall()  # fmt: skip
    if not rows:
        raise RuntimeError("no exchange rates yet; run `aggctl seed`")
    return Rates(rows[0]["rate_date"], {r["currency"]: r["per_eur"] for r in rows})
