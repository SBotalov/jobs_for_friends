from typing import Any
from urllib.parse import quote

from app.ingestion.adapters.base import Adapter, SchemaError, collect
from app.ingestion.models import Listing, RawLocation, SourceJob

WORKPLACE = {"REMOTE": "Remote", "HYBRID": "Hybrid", "ON_SITE": "On-site"}  # the first one that any place of a job has


class Rippling(Adapter):
    """The list behind the careers pages on ats.rippling.com. It isn't documented. So all companies together share one slow
    pace and one break after a refusal (http.VENDORS), and `aggctl source rippling off` stops everything.

    The careers pages themselves turn programs away, so nothing here opens them. The list has no posting dates, no ETag and
    not the company's name, which is read once from the details of one job."""

    source_id = "rippling"
    name = "Rippling"
    legal_tier = "t2_undocumented"
    delay_ms = 2000
    checks_job_pages = False

    def listing_url(self, key: str) -> str:
        return f"{_board(key)}/jobs?page=0&pageSize=1000"  # one request instead of one per 20 jobs

    def name_page(self, key: str, listing: Listing) -> str | None:
        return f"{_board(key)}/jobs/{quote(listing.items[0].external_id, safe='')}" if listing.items else None

    def parse(self, payload: Any, key: str = "") -> Listing:
        """A job in several places is one row per place, all with the same id."""
        if not isinstance(payload, dict) or not isinstance(payload.get("items"), list):
            raise SchemaError("expected an object with an 'items' list")
        jobs: dict[Any, dict] = {}
        for i, row in enumerate(payload["items"]):
            ident = row.get("id") if isinstance(row, dict) else None
            first = jobs.setdefault(ident or i, {"rows": []})  # a row without an id fails on its own in collect
            first["rows"].append(row)
        listing = collect(jobs.values(), lambda j: _job(j["rows"]))
        if payload.get("totalItems") != len(payload["items"]):
            listing.complete = False
        return listing


def _board(key: str) -> str:
    return f"https://api.rippling.com/platform/api/ats/v2/board/{quote(key, safe='')}"


def _job(rows: list[dict]) -> SourceJob:
    j = rows[0]
    places = [p for row in rows for p in row.get("locations") or []]
    kinds = {p.get("workplaceType") for p in places}
    locations = {loc.text: loc for p in places if (loc := _location(p))}
    department = j.get("department") or {}
    return SourceJob(
        external_id=j["id"],
        source_url=j["url"],
        title=j["name"],
        locations=list(locations.values()),
        workplace_raw=next((label for kind, label in WORKPLACE.items() if kind in kinds), None),
        department_raw=department.get("name"),
    )


def _location(p: dict) -> RawLocation | None:
    parts = [(p.get(k) or "").strip() for k in ("city", "state", "country")]
    address = ", ".join(dict.fromkeys(x for x in parts if x))
    text = (p.get("name") or "").strip()
    if not text or "outside" in text.lower():  # "Remote (Outside the US)" would be read as the US
        text = address
    return RawLocation(text=text, fallback=address or None, country=p.get("countryCode") or None) if text else None
