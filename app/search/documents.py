"""Builds one card per group of postings. The search index stores these; company pages build them straight from Postgres."""

from collections import defaultdict
from datetime import datetime
from decimal import Decimal
from typing import Any

from psycopg import AsyncConnection

from app.normalize.gazetteer import REGIONS, REMOTE_ID, ZONES, Place, gazetteer, zones_of

MAX_POSTINGS = 100  # links kept per card
SYMBOLS = {"USD": "$", "EUR": "€", "GBP": "£", "CAD": "CA$", "AUD": "A$", "INR": "₹", "JPY": "¥"}


async def build(conn: AsyncConnection, cluster_ids: list[int]) -> list[dict[str, Any]]:
    """Groups with no visible posting are left out, which is how callers know to delete them."""
    jobs = await (await conn.execute(
        """WITH first_batch AS (
             SELECT target_id, min(first_seen_at) AS at FROM job_posting
             WHERE target_id IN (SELECT target_id FROM job_posting WHERE cluster_id = ANY(%(ids)s)) GROUP BY target_id)
           SELECT j.id, j.cluster_id, j.is_canonical, j.title_raw, j.title_normalized, j.seniority::text, j.workplace::text,
                  j.employment_types::text[], j.remote_scope, j.language, j.source_url, j.attribution,
                  j.posted_at, j.refreshed_at,
                  CASE WHEN j.first_seen_at > b.at THEN j.first_seen_at END AS found_at,
                  -- What a newly added board already had isn't news, unless it was just posted
                  CASE WHEN j.first_seen_at > b.at OR j.posted_at > j.first_seen_at - interval '2 days'
                       THEN j.first_seen_at END AS new_at,
                  j.salary_min_usd_year, j.salary_max_usd_year, j.quality_flags, j.target_id, j.source_id,
                  c.id AS company_id, c.slug AS company_slug, c.name AS company_name, s.name AS source_name
           FROM job_posting j JOIN company c ON c.id = j.company_id JOIN source s ON s.id = j.source_id
             JOIN first_batch b ON b.target_id = j.target_id
           WHERE j.cluster_id = ANY(%(ids)s) AND j.status = 'active' AND c.status = 'active'
             AND NOT j.quality_flags && ARRAY['title_suspicious', 'link_suspicious']
           ORDER BY j.cluster_id, j.is_canonical DESC, j.posted_at DESC NULLS LAST, j.id""", {"ids": cluster_ids}
    )).fetchall()  # fmt: skip
    ids = [j["id"] for j in jobs]
    places: dict[int, list[dict]] = defaultdict(list)
    for r in await (await conn.execute(
        "SELECT job_id, raw, place_id FROM job_posting_location WHERE job_id = ANY(%s) ORDER BY job_id, ordinal", (ids,)
    )).fetchall():  # fmt: skip
        places[r["job_id"]].append(r)
    pay: dict[int, list[dict]] = defaultdict(list)
    for r in await (await conn.execute(
        """SELECT job_id, currency, period::text, min_amount, max_amount, min_usd_year, max_usd_year
           FROM job_salary WHERE job_id = ANY(%s) ORDER BY job_id, ordinal""", (ids,)
    )).fetchall():  # fmt: skip
        pay[r["job_id"]].append(r)

    groups: dict[int, list[dict]] = defaultdict(list)
    for j in jobs:
        groups[j["cluster_id"]].append(j)
    return [_document(members, places, pay) for members in groups.values()]


def _document(members: list[dict], places: dict[int, list[dict]], pay: dict[int, list[dict]]) -> dict[str, Any]:
    gaz = gazetteer()
    main = members[0]
    found: dict[int, Place] = {}
    labels: dict[str, None] = {}
    postings = []
    for j in members:
        own, where = [], []
        for r in places[j["id"]]:
            place = gaz.by_id.get(r["place_id"]) if r["place_id"] else None
            own.append(place.label if place else r["raw"])
            if place:
                found[place.id] = place
            # What each location matches, so that a card can lead with the one the visitor filtered by
            where.append([*map(str, _ancestors(place)), *zones_of(place)] if place else [])
        labels |= dict.fromkeys(own)
        postings.append({"id": j["id"], "title": j["title_raw"], "locations": own, "where": where,
                         "url": j["source_url"], "new_at": _seconds(j["new_at"]), **_dates([j])})  # fmt: skip
    bands = [b for j in members for b in pay[j["id"]]]
    usd = [v for b in bands for v in (b["min_usd_year"], b["max_usd_year"]) if v]
    flags = {f for j in members for f in j["quality_flags"]}
    dates = _dates(members)
    return {
        "id": main["cluster_id"],
        "job_id": main["id"],
        "openings": len(members),
        "title": main["title_raw"],
        "title_normalized": main["title_normalized"],
        "company_id": main["company_id"],
        "company_slug": main["company_slug"],
        "company_name": main["company_name"],
        "seniority": main["seniority"],
        "workplace": main["workplace"],
        "employment_types": sorted({t for j in members for t in j["employment_types"]}) or ["unknown"],
        "remote_scope": sorted({s for j in members for s in j["remote_scope"]}),
        "scope_stated": main["workplace"] == "remote" and "remote_scope_inferred" not in main["quality_flags"],
        "locations": list(labels),
        "place_ids": sorted({i for p in found.values() for i in _ancestors(p)}),
        "zones": [z for z in ZONES if any(z in zones_of(p) for p in found.values())],
        "countries": sorted({c for p in found.values() for c in _countries(p)}),
        "postings": postings[:MAX_POSTINGS],
        "has_salary": bool(bands),
        "salary_display": salary_text(bands),
        "salary_min_usd_year": min(usd) if usd else None,
        "salary_max_usd_year": max(usd) if usd else None,
        "language": main["language"],
        "new_at": max(_seconds(j["new_at"]) for j in members),  # when something about this card was last new
        **dates,
        "fresh_at": max(dates["listed_at"], dates["updated_at"]),  # for the Newest order
        "quality": 1 if "evergreen" in flags else 2 if "location_unresolved" in flags else 3,
        "source": main["source_id"],
        "source_name": main["source_name"],
        "target_id": main["target_id"],
    }


def card(doc: dict[str, Any], place: Place | None = None, zones: list[str] | None = None) -> dict[str, Any]:
    """Puts the postings and locations that match the filters first, so the card links to what the visitor asked for."""
    wanted = {str(place.id)} if place else set()
    wanted |= set(zones or ())

    def misses(where: list[str]) -> int:
        return -len(wanted.intersection(where))

    postings = []
    for p in doc["postings"]:
        pairs = sorted(zip(p["locations"], p["where"], strict=True), key=lambda pair: misses(pair[1])) if wanted else None
        best = misses(pairs[0][1]) if pairs else 0
        postings.append((best, p | {"locations": [label for label, _ in pairs]} if pairs else p))
    postings = [p for _, p in sorted(postings, key=lambda x: x[0])]
    locations = list(dict.fromkeys(loc for p in postings for loc in p["locations"]))
    return doc | {"postings": postings, "main": postings[0], "locations": locations}


def _seconds(when: datetime | None) -> int:
    return int(when.timestamp()) if when else 0


def _dates(members: list[dict]) -> dict[str, Any]:
    """The newest date, and what it means. A group is as fresh as its newest posting.

    posted: the source says so. found: no date, but the job appeared after our first look at the board.
    unknown: it was already there when we first looked, so it gets no date and never counts as new.
    updated_at: after that date, a job was updated (by itself, not in a mass update) or it came back. Otherwise 0.
    """
    listed_at, date_kind = 0, "unknown"
    for kind, key in (("posted", "posted_at"), ("found", "found_at")):
        if dates := [j[key] for j in members if j[key]]:
            listed_at, date_kind = _seconds(max(dates)), kind
            break
    updated_at = max(_seconds(j["refreshed_at"]) for j in members)
    return {"listed_at": listed_at, "date_kind": date_kind, "updated_at": updated_at if updated_at > listed_at else 0}


def _ancestors(place: Place) -> list[int]:
    """A city, its state and its country, so that one id matches everything inside a place."""
    gaz, ids, current = gazetteer(), [], place
    while current:
        ids.append(current.id)
        current = gaz.by_id.get(current.parent_id) if current.parent_id else None
    return ids


def _countries(place: Place) -> list[str]:
    """Countries a job is open to. A job in "EMEA" counts for Germany, and a worldwide one for every country."""
    if place.slug == "worldwide":
        return list(gazetteer().countries)
    if place.id == REMOTE_ID:
        return []
    return REGIONS[place.slug][2] if place.kind == "region" else [place.country]


def salary_text(bands: list[dict]) -> str | None:
    """Only amounts in the same currency and period are combined; the first kind stated wins."""
    if not bands:
        return None
    first = bands[0]
    same = [b for b in bands if (b["currency"], b["period"]) == (first["currency"], first["period"])]
    lows = [b["min_amount"] or b["max_amount"] for b in same]
    highs = [b["max_amount"] or b["min_amount"] for b in same]
    low, high = min(lows), max(highs)
    text = money(low, first["currency"])
    if high != low:
        text += f"–{money(high, first['currency'])}"
    elif all(b["max_amount"] is None for b in same):
        text = f"from {text}"
    elif all(b["min_amount"] is None for b in same):
        text = f"up to {text}"
    text += f" {'an' if first['period'] == 'hour' else 'a'} {first['period']}"
    return f"{text}, plus other ranges" if len(same) < len(bands) else text


def money(amount: Decimal, currency: str) -> str:
    digits = f"{amount:,.2f}" if amount != amount.to_integral_value() else f"{amount:,.0f}"
    symbol = SYMBOLS.get(currency)
    return f"{symbol}{digits}" if symbol else f"{currency} {digits}"
