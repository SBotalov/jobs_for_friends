"""Jobs that a signed-in person saved, marked as applied or hid.

A mark belongs to one posting and, through it, to the card that shows the posting. A card has at most one mark. It keeps
the mark when its postings are replaced by others with the same title, level and workplace at the same company.
"""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from psycopg import AsyncConnection

from app.normalize.gazetteer import gazetteer
from app.normalize.job import cluster_key
from app.search.documents import build

STATES = {"saved": "Saved", "applied": "Applied", "hidden": "Hidden"}
PER_PAGE = 50
MAX_MARKS = 5000  # per person
# A job that was just hidden stays in the results as a grey line with Undo. If it left at once, the next page would
# start further down, and the person would never see the jobs that moved up.
STAYS_IN_RESULTS = timedelta(hours=1)


class TooMany(Exception):
    pass


@dataclass(frozen=True)
class Mark:
    job_id: int
    state: str
    marked_at: datetime


async def marks(conn: AsyncConnection, user_id: int) -> dict[int, Mark]:
    """Every card this person marked, by the card's id. If two marks meet on one card, the newer one counts."""
    rows = await (await conn.execute(
        """SELECT c.id AS card, m.job_id, m.state, m.marked_at FROM user_job m
             JOIN dedup_cluster c ON c.company_id = m.company_id AND c.cluster_key = m.cluster_key WHERE m.user_id = %(user)s
           UNION
           SELECT j.cluster_id, m.job_id, m.state, m.marked_at FROM user_job m
             JOIN job_posting j ON j.id = m.job_id WHERE m.user_id = %(user)s AND j.cluster_id IS NOT NULL
           ORDER BY marked_at, job_id""", {"user": user_id}
    )).fetchall()  # fmt: skip
    return {r["card"]: Mark(r["job_id"], r["state"], r["marked_at"]) for r in rows}


def left_out(mine: dict[int, Mark]) -> list[int]:
    """Cards that no longer appear in this person's search results."""
    before = datetime.now(UTC) - STAYS_IN_RESULTS
    return [card for card, m in mine.items() if m.state == "hidden" and m.marked_at < before]


async def mark(conn: AsyncConnection, user_id: int, job_id: int, state: str | None) -> bool:
    """Puts a mark on the card with this posting, in place of an earlier one. None takes the mark away.

    False means that we no longer have the posting, so it can't be marked (again).
    """
    job = await (await conn.execute(
        """SELECT j.company_id, j.cluster_id, j.title_raw, j.title_normalized, j.seniority::text, j.workplace::text, j.source_url,
                  c.name AS company_name
           FROM job_posting j JOIN company c ON c.id = j.company_id WHERE j.id = %s""", (job_id,)
    )).fetchone()  # fmt: skip
    if not job:  # closed more than 30 days ago: only the mark itself is left
        if state:
            cur = await conn.execute(
                "UPDATE user_job SET state = %s, marked_at = now() WHERE user_id = %s AND job_id = %s", (state, user_id, job_id)
            )
            return cur.rowcount > 0
        await conn.execute("DELETE FROM user_job WHERE user_id = %s AND job_id = %s", (user_id, job_id))
        return False

    key = cluster_key(job["title_normalized"], job["seniority"], job["workplace"])
    await conn.execute(
        """DELETE FROM user_job WHERE user_id = %s AND (job_id = %s OR (company_id = %s AND cluster_key = %s)
             OR job_id IN (SELECT id FROM job_posting WHERE cluster_id = %s))""",
        (user_id, job_id, job["company_id"], key, job["cluster_id"]),
    )
    if not state:
        return True
    n = (await (await conn.execute("SELECT count(*) AS n FROM user_job WHERE user_id = %s", (user_id,))).fetchone())["n"]
    if n >= MAX_MARKS:
        raise TooMany
    places = await (await conn.execute(
        "SELECT raw, place_id FROM job_posting_location WHERE job_id = %s ORDER BY ordinal LIMIT 2", (job_id,)
    )).fetchall()  # fmt: skip
    known = gazetteer().by_id
    location = " · ".join(known[p["place_id"]].label if p["place_id"] in known else p["raw"] for p in places)
    await conn.execute(
        """INSERT INTO user_job (user_id, job_id, state, company_id, cluster_key, title, company_name, location, url)
           VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
           ON CONFLICT (user_id, job_id) DO UPDATE SET state = EXCLUDED.state, marked_at = now()""",  # two quick clicks
        (user_id, job_id, state, job["company_id"], key, job["title_raw"], job["company_name"], location, job["source_url"]),
    )
    return True


async def counts(conn: AsyncConnection, user_id: int) -> dict[str, int]:
    rows = await (await conn.execute(
        "SELECT state, count(*) AS n FROM user_job WHERE user_id = %s GROUP BY state", (user_id,)
    )).fetchall()  # fmt: skip
    return dict.fromkeys(STATES, 0) | {r["state"]: r["n"] for r in rows}


async def cards(conn: AsyncConnection, user_id: int, state: str, page: int) -> list[dict[str, Any]]:
    """One page of this person's jobs, the latest mark first. Open jobs look as they do in search, led by the marked
    posting. The others are shown as they were when they were marked."""
    rows = await (await conn.execute(
        """SELECT m.*, j.status::text AS status, j.cluster_id, g.id AS open_card,
                  CASE WHEN c.status = 'active' THEN c.slug END AS company_slug
           FROM user_job m LEFT JOIN job_posting j ON j.id = m.job_id LEFT JOIN company c ON c.id = m.company_id
             LEFT JOIN dedup_cluster g ON g.company_id = m.company_id AND g.cluster_key = m.cluster_key
           WHERE m.user_id = %s AND m.state = %s ORDER BY m.marked_at DESC, m.job_id DESC LIMIT %s OFFSET %s""",
        (user_id, state, PER_PAGE, (page - 1) * PER_PAGE),
    )).fetchall()  # fmt: skip
    live = {d["id"]: d for d in await build(conn, [r["cluster_id"] for r in rows if r["status"] == "active"])}
    out = []
    for r in rows:
        card = live.get(r["cluster_id"]) if r["status"] == "active" else None
        if card and any(p["id"] == r["job_id"] for p in card["postings"]):
            postings = sorted(card["postings"], key=lambda p: p["id"] != r["job_id"])
            card = card | {"postings": postings, "locations": list(dict.fromkeys(x for p in postings for x in p["locations"]))}
        else:
            where = [r["location"]] if r["location"] else []
            posting = {"id": r["job_id"], "title": r["title"], "url": r["url"], "locations": where}
            card = {"postings": [posting], "locations": where, "openings": 1, "employment_types": [],
                    "company_name": r["company_name"], "company_slug": r["company_slug"]}  # fmt: skip
        out.append(card | {
            "main": card["postings"][0], "mark": Mark(r["job_id"], r["state"], r["marked_at"]),
            # "hidden" isn't closed: we couldn't check that board lately
            "closed": r["status"] in (None, "expired", "removed"), "open_again": r["open_card"] is not None,
        })  # fmt: skip
    return out
