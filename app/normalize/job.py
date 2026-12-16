"""SourceJob -> the values we store. Pure and deterministic, so a saved response always gives the same rows."""

import hashlib
import json
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal

from app.ingestion.models import RawSalary, SourceJob
from app.normalize import title as T
from app.normalize.gazetteer import REMOTE_ID, gazetteer
from app.normalize.location import Resolved, resolve_locations, scope_of

# Raise this after changing any rule, so that the next crawl re-processes every job. `aggctl replay` does it at once.
NORMALIZER_VERSION = 7

PER_YEAR = {"hour": 2080, "day": 260, "week": 52, "month": 12, "year": 1}
PLAUSIBLE_USD = {"hour": (5, 500), "day": (40, 4_000), "week": (200, 20_000), "month": (400, 80_000), "year": (8_000, 2_000_000)}
WORKPLACE = {"remote": "remote", "hybrid": "hybrid", "onsite": "onsite", "on-site": "onsite", "on site": "onsite"}

# A level field helps where the title has none. "Associate", "Mid-Senior level" and "Executive" are left out: Workable's
# customers use them for anything from a sales executive to a CEO.
STATED_LEVEL = {"internship": "intern", "entry level": "entry", "director": "director"}


@dataclass
class Rates:
    """Units of each currency per euro, from the ECB."""

    day: date
    per_eur: dict[str, Decimal]

    def to_usd(self, amount: Decimal, currency: str) -> Decimal | None:
        if currency == "USD":
            return amount
        rate, usd = self.per_eur.get(currency), self.per_eur.get("USD")
        return amount / rate * usd if rate and usd else None


@dataclass
class Salary:
    stated: RawSalary
    min_usd_year: int | None
    max_usd_year: int | None


@dataclass
class NormalizedJob:
    source: SourceJob
    title_normalized: str
    seniority: str
    employment_types: list[str]
    workplace: str
    remote_scope: list[str]
    locations: list[Resolved]
    salaries: list[Salary]
    quality_flags: list[str] = field(default_factory=list)

    @property
    def cluster_key(self) -> bytes:
        return cluster_key(self.title_normalized, self.seniority, self.workplace)


def cluster_key(title_normalized: str, seniority: str, workplace: str) -> bytes:
    return hashlib.sha256("\x1f".join((title_normalized, seniority, workplace)).encode()).digest()


def content_hash(job: SourceJob) -> bytes:
    """Changes when a fact changes. `source_updated_at` is left out: it moves without any visible change."""
    facts = job.model_dump(mode="json", exclude={"source_updated_at"})
    # Fields added later count only where they are used; otherwise every stored job would look changed.
    if facts["seniority_raw"] is None:
        del facts["seniority_raw"]
    for loc in facts["locations"]:
        if not loc["is_address"]:
            del loc["is_address"]
    return hashlib.sha256(json.dumps([NORMALIZER_VERSION, facts], sort_keys=True).encode()).digest()


def listing_hash(hashes: dict[str, bytes]) -> bytes:
    h = hashlib.sha256()
    for ext in sorted(hashes):
        h.update(ext.encode() + b"\0" + hashes[ext])
    return h.digest()


def normalize(job: SourceJob, rates: Rates) -> NormalizedJob:
    loc = resolve_locations(job.locations)
    level = T.seniority(job.title)
    if level == "unknown":
        level = STATED_LEVEL.get((job.seniority_raw or "").strip().lower(), level)
    stated = WORKPLACE.get((job.workplace_raw or "").strip().lower())
    workplace = stated or loc.workplace or T.title_workplace(job.title) or "unknown"
    flags = T.quality_flags(job.title)
    if loc.unresolved:
        flags.append("location_unresolved")

    scope: list[str] = []
    if workplace == "remote":
        scope = loc.remote_scope
        if not scope:  # nothing says where you may work from; the job's own countries are the best we have
            scope = scope_of([r.place for r in loc.places if r.place])
            flags.append("remote_scope_inferred")

    locations = loc.places
    if not locations and workplace in ("remote", "unknown"):
        # No city or country: the location is "Remote" (decided 2026-12-15). Where the source says nothing at all, that
        # is an assumption, so it's flagged. Jobs marked hybrid or on site without a place are never called remote.
        if workplace == "unknown":
            workplace = "remote"
            flags.append("remote_assumed")
        locations = [Resolved("Remote", gazetteer().by_id[REMOTE_ID])]

    return NormalizedJob(
        source=job,
        title_normalized=T.normalize_title(job.title, level, {r.place.id for r in loc.places if r.place}),
        seniority=level,
        employment_types=T.employment_types(job.title, job.employment_type_raw),
        workplace=workplace,
        remote_scope=scope,
        locations=locations,
        salaries=[s for raw in job.salary if (s := _salary(raw, rates))],
        quality_flags=flags,
    )


def _salary(raw: RawSalary, rates: Rates) -> Salary | None:
    """None if the range is the wrong way round or not a believable wage for its period."""
    if raw.min_amount and raw.max_amount and raw.min_amount > raw.max_amount:
        return None
    usd = [rates.to_usd(a, raw.currency) if a else None for a in (raw.min_amount, raw.max_amount)]
    low, high = PLAUSIBLE_USD[raw.period]
    if any(u is not None and not low <= u <= high for u in usd):
        return None
    a, b = (round(u * PER_YEAR[raw.period]) if u is not None else None for u in usd)
    return Salary(raw, a, b)
