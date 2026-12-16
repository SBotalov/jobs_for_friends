"""What a visitor can ask for, and how that becomes a Meilisearch request (05 §6). The URL is the only state."""

import time
from typing import Any, Literal
from urllib.parse import urlencode

from pydantic import BaseModel, Field, field_validator

from app.normalize.gazetteer import REGIONS, REMOTE_ID, ZONES, Place, fold, gazetteer
from app.normalize.location import resolve_one
from app.search.backend import Meilisearch

PER_PAGE = 20
MAX_PAGE = 50

# What can be chosen. Jobs that don't state a fact are "unknown" in the index, which isn't offered as a filter.
WORKPLACES = {"remote": "Remote", "hybrid": "Hybrid", "onsite": "On site"}
LEVELS = {
    "intern": "Intern", "entry": "Entry level", "junior": "Junior", "mid": "Mid-level", "senior": "Senior", "lead": "Lead",
    "staff": "Staff", "principal": "Principal", "manager": "Manager", "director": "Director", "vp": "VP",
    "executive": "Executive",
}  # fmt: skip
TYPES = {
    "full_time": "Full-time", "part_time": "Part-time", "contract": "Contract", "temporary": "Temporary",
    "internship": "Internship", "working_student": "Working student", "apprenticeship": "Apprenticeship",
    "volunteer": "Volunteer",
}  # fmt: skip
POSTED = {"1d": "Last 24 hours", "3d": "Last 3 days", "7d": "Last week", "30d": "Last month"}
SORTS = {"": "Best match", "newest": "Newest", "pay": "Highest pay"}
FACETS = {"zone": "zones", "workplace": "workplace", "level": "seniority", "type": "employment_types", "company": "company_slug"}


class SearchQuery(BaseModel):
    q: str = Field("", max_length=200)
    place: str = Field("", max_length=120)  # slug, e.g. berlin-de
    zone: list[str] = []
    workplace: list[str] = []
    level: list[str] = []
    type: list[str] = []
    company: list[str] = Field([], max_length=20)
    posted: Literal["", "1d", "3d", "7d", "30d"] = ""
    pay: bool = False
    pay_min: int | None = Field(None, ge=0, le=10_000_000)
    sort: Literal["", "newest", "pay"] = ""
    page: int = Field(1, ge=1, le=MAX_PAGE)

    @field_validator("q")
    @classmethod
    def _trim(cls, v: str) -> str:
        return " ".join(v.split())

    @field_validator("zone", "workplace", "level", "type")
    @classmethod
    def _known(cls, v: list[str], info) -> list[str]:
        allowed = {"zone": ZONES, "workplace": WORKPLACES, "level": LEVELS, "type": TYPES}[info.field_name]
        return [x for x in allowed if x in v]  # drops unknown values and fixes the order

    def url(self, **changes: Any) -> str:
        """Canonical address: fixed order, no empty values. Any change of filter goes back to page 1."""
        data = self.model_dump() | {"page": 1} | changes
        pairs: list[tuple[str, Any]] = []
        for key, value in data.items():
            if isinstance(value, list):
                pairs += [(key, v) for v in value]
            elif value is True:
                pairs.append((key, "1"))
            elif value and not (key == "page" and value == 1):
                pairs.append((key, value))
        return "/jobs" + (f"?{urlencode(pairs)}" if pairs else "")


def place_by_slug(slug: str) -> Place | None:
    gaz = gazetteer()
    if not hasattr(gaz, "by_slug"):
        gaz.by_slug = {p.slug: p for p in gaz.by_id.values()}
    return gaz.by_slug.get(slug)


def _in(attribute: str, values: list) -> str:
    quoted = ", ".join('"' + str(v).replace("\\", "").replace('"', "") + '"' for v in values)
    return f"{attribute} IN [{quoted}]"


def typed_place(text: str) -> Place | None:
    """What a visitor typed into the place box. "Remote" is a place here, although it's nowhere on a map."""
    return gazetteer().by_id[REMOTE_ID] if fold(text) == "remote" else resolve_one(text)


def place_filter(place: Place) -> str:
    if place.id == REMOTE_ID:  # every remote job, including those that also name a country
        return "workplace = remote"
    if place.kind == "country":
        return _in("countries", [place.country])
    if place.kind == "region" and place.slug != "worldwide":
        return _in("countries", REGIONS[place.slug][2])
    return _in("place_ids", [place.id])


def filters(query: SearchQuery, place: Place | None, skip: str | None = None) -> list[str]:
    out = [_in(attr, values) for key, attr in FACETS.items() if key != skip and (values := getattr(query, key))]
    if place:
        out.append(place_filter(place))
    if query.posted:
        since = int(time.time()) - int(query.posted[:-1]) * 86_400
        out.append(f"listed_at >= {since}")
    if query.pay or query.pay_min or query.sort == "pay":
        out.append("has_salary = true")
    if query.pay_min:
        out.append(f"salary_max_usd_year >= {query.pay_min}")
    return out


class SearchResult(BaseModel):
    hits: list[dict[str, Any]]
    total: int
    pages: int
    partial: bool = False  # no job matched every word
    facets: dict[str, dict[str, int]]  # 'workplace' -> {'remote': 12}; also 'countries'


async def search(backend: Meilisearch, query: SearchQuery, place: Place | None) -> SearchResult:
    """Every word has to match. Only if that finds nothing, jobs that match some of the words are shown instead."""
    result = await _search(backend, query, place, "all")
    if result.total == 0 and " " in query.q:
        result = await _search(backend, query, place, "last")
        result.partial = result.total > 0
    return result


async def _search(backend: Meilisearch, query: SearchQuery, place: Place | None, matching: str) -> SearchResult:
    sort = {"newest": ["listed_at:desc"], "pay": ["salary_max_usd_year:desc"]}.get(query.sort)
    base: dict[str, Any] = {"q": query.q, "matchingStrategy": matching}
    main = base | {"filter": filters(query, place), "page": query.page, "hitsPerPage": PER_PAGE,
                   "facets": [*FACETS.values(), "countries"]}  # fmt: skip
    if sort:
        main["sort"] = sort
    selected = [key for key in FACETS if getattr(query, key)]
    # Counts inside a group ignore that group's own selection, so the other options stay useful.
    extra = [base | {"filter": filters(query, place, skip=key), "limit": 0, "facets": [FACETS[key]]} for key in selected]
    first, *rest = await backend.multi_search([main, *extra])

    facets = {key: first["facetDistribution"].get(attr, {}) for key, attr in FACETS.items()}
    # Every card has exactly one workplace, so these add up to the true total; totalHits stops at 1,000.
    total = sum(facets["workplace"].values())
    for key, result in zip(selected, rest, strict=True):
        facets[key] = result["facetDistribution"].get(FACETS[key], {})
    facets["countries"] = first["facetDistribution"].get("countries", {})
    return SearchResult(hits=first["hits"], total=total, pages=min(first["totalPages"], MAX_PAGE), facets=facets)
