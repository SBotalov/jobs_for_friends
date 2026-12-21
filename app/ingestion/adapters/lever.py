from datetime import UTC, datetime
from typing import Any

from app.ingestion.adapters.base import Adapter, SchemaError, collect
from app.ingestion.models import Listing, RawLocation, RawSalary, SourceJob

# Lever names intervals like "per-year-salary", "per-hour-wage", "per-month-salary".
PERIODS = ("hour", "day", "week", "month", "year")


class Lever(Adapter):
    """Documented postings API. Its robots.txt asks for one request per second.

    Lever runs a second copy for companies whose data stays in the EU: the same API at api.eu.lever.co, with job
    pages at jobs.eu.lever.co. Those boards are stored as "eu:<board>"."""

    source_id = "lever"
    name = "Lever"
    strip_fields = frozenset({
        "description", "descriptionPlain", "descriptionBody", "descriptionBodyPlain", "opening", "openingPlain",
        "additional", "additionalPlain", "lists", "salaryDescription", "salaryDescriptionPlain",
    })  # fmt: skip

    def listing_url(self, key: str) -> str:
        eu, board = _server(key)
        return f"https://api.{eu}lever.co/v0/postings/{board}?mode=json"

    def board_page(self, key: str) -> str:
        eu, board = _server(key)
        return f"https://jobs.{eu}lever.co/{board}"

    def parse(self, payload: Any, key: str = "") -> Listing:
        if not isinstance(payload, list):
            raise SchemaError("expected a list of postings")
        return collect(payload, self._job)

    @staticmethod
    def _job(j: dict) -> SourceJob:
        cat = j.get("categories") or {}
        texts = list(dict.fromkeys(t for t in [cat.get("location"), *(cat.get("allLocations") or [])] if t))
        country = j.get("country") or None
        created = j.get("createdAt")
        return SourceJob(
            external_id=j["id"],
            source_url=j["hostedUrl"],
            title=j["text"],
            # `country` describes the primary location only
            locations=[RawLocation(text=t, country=country if i == 0 else None) for i, t in enumerate(texts)],
            employment_type_raw=cat.get("commitment"),
            workplace_raw=j.get("workplaceType"),
            department_raw=cat.get("department") or cat.get("team"),
            salary=_salary(j.get("salaryRange")),
            posted_at=datetime.fromtimestamp(created / 1000, UTC) if created else None,
        )


def _server(key: str) -> tuple[str, str]:
    """'eu:xentral' -> ('eu.', 'xentral'), 'palantir' -> ('', 'palantir')"""
    return ("eu.", key.removeprefix("eu:")) if key.startswith("eu:") else ("", key)


def _salary(r: dict | None) -> list[RawSalary]:
    if not r or not r.get("currency") or not (r.get("min") or r.get("max")):
        return []
    period = next((p for p in PERIODS if p in (r.get("interval") or "")), None)
    if period is None:  # "one-time" and unknown intervals can't be compared with other pay
        return []
    return [RawSalary(currency=r["currency"].upper(), period=period,
                      min_amount=r.get("min") or None, max_amount=r.get("max") or None)]  # fmt: skip
