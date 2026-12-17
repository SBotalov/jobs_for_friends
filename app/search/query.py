"""What a visitor can ask for, and how that becomes a Meilisearch request (05 §6). The URL is the only state."""

import time
from collections.abc import Iterable
from typing import Any, Literal, NamedTuple
from urllib.parse import urlencode

from pydantic import BaseModel, Field, ValidationError, field_validator
from starlette.datastructures import QueryParams

from app.normalize.gazetteer import REGIONS, REMOTE_ID, ZONES, Place, fold, gazetteer
from app.normalize.location import resolve_one
from app.search.backend import Meilisearch

PER_PAGE = 20
MAX_PAGE = 50
MAX_NEW = 100  # new jobs looked up for one saved search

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


def read(params: QueryParams) -> SearchQuery:
    """From an address. What isn't valid is left out, so that a mangled link still works."""
    raw = {k: params.getlist(k) if k in FACETS else params[k] for k in SearchQuery.model_fields if params.get(k)}
    try:
        return SearchQuery.model_validate(raw)
    except ValidationError as exc:
        bad = {e["loc"][0] for e in exc.errors()}
        return SearchQuery.model_validate({k: v for k, v in raw.items() if k not in bad})


def place_phrase(place: Place) -> str:
    """'Berlin, Germany', but 'the United States'"""
    the = ("United", "European", "Netherlands", "Philippines", "Nordics", "Americas", "Isle", "Bahamas", "Maldives")
    return f"the {place.label}" if place.kind in ("country", "region") and place.name.startswith(the) else place.label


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


async def search(backend: Meilisearch, query: SearchQuery, place: Place | None, left_out: Iterable[int] = ()) -> SearchResult:
    """Every word has to match. Only if that finds nothing, jobs that match some of the words are shown instead.
    `left_out` are cards that the visitor hid."""
    without = _without(left_out)
    result = await _search(backend, query, place, "all", without)
    if result.total == 0 and " " in query.q:
        result = await _search(backend, query, place, "last", without)
        result.partial = result.total > 0
    return result


async def _search(backend: Meilisearch, query: SearchQuery, place: Place | None, matching: str,
                  without: list[str]) -> SearchResult:  # fmt: skip
    sort = {"newest": ["listed_at:desc"], "pay": ["salary_max_usd_year:desc"]}.get(query.sort)
    base: dict[str, Any] = {"q": query.q, "matchingStrategy": matching}
    main = base | {"filter": filters(query, place) + without, "page": query.page, "hitsPerPage": PER_PAGE,
                   "facets": [*FACETS.values(), "countries"]}  # fmt: skip
    if sort:
        main["sort"] = sort
    selected = [key for key in FACETS if getattr(query, key)]
    # Counts inside a group ignore that group's own selection, so the other options stay useful.
    extra = [base | {"filter": filters(query, place, skip=key) + without, "limit": 0, "facets": [FACETS[key]]}
             for key in selected]  # fmt: skip
    first, *rest = await backend.multi_search([main, *extra])

    facets = {key: first["facetDistribution"].get(attr, {}) for key, attr in FACETS.items()}
    # Every card has exactly one workplace, so these add up to the true total; totalHits stops at 1,000.
    total = sum(facets["workplace"].values())
    for key, result in zip(selected, rest, strict=True):
        facets[key] = result["facetDistribution"].get(FACETS[key], {})
    facets["countries"] = first["facetDistribution"].get("countries", {})
    return SearchResult(hits=first["hits"], total=total, pages=min(first["totalPages"], MAX_PAGE), facets=facets)


def _without(cards: Iterable[int]) -> list[str]:
    cards = list(cards)
    return [f"id NOT IN [{', '.join(map(str, cards))}]"] if cards else []


class New(NamedTuple):
    cards: list[dict[str, Any]]
    more: bool = False  # there are more than we looked up

    @property
    def count(self) -> str:
        return f"{len(self.cards)}{'+' if self.more else ''}"


async def new_jobs(backend: Meilisearch, searches: list[tuple[SearchQuery, Place | None, int]],
                   left_out: Iterable[int] = ()) -> list[New]:  # fmt: skip
    """For each search, the cards that appeared in it after a moment (in seconds), best match first, at most MAX_NEW.

    A card that gets another opening is new only where none of its openings was before: the same role in Berlin is news
    for someone who looks in Berlin, but not for someone who looks everywhere.
    """
    if not searches:
        return []
    requests, without = [], _without(left_out)
    for query, place, since in searches:
        if query.posted == "1d":  # a job can be found more than a day after it was posted, and "new" already says enough
            query = query.model_copy(update={"posted": "3d"})
        requests.append({"q": query.q, "matchingStrategy": "all", "limit": MAX_NEW,
                         "filter": [*filters(query, place), *without, f"new_at > {since}"]})  # fmt: skip
    found = []
    for (query, place, since), result in zip(searches, await backend.multi_search(requests), strict=True):
        hits = [hit | {"appeared": appeared(hit, query, place)} for hit in result["hits"]]
        found.append(New([hit for hit in hits if hit["appeared"] > since], len(hits) == MAX_NEW))
    return found


def appeared(hit: dict[str, Any], query: SearchQuery, place: Place | None) -> int:
    """When the first opening that fits the search's place and zones appeared. 0: it was there before we looked."""

    def fits(where: list[str]) -> bool:
        return (not place or place.id == REMOTE_ID or str(place.id) in where) and \
            (not query.zone or not set(query.zone).isdisjoint(where))  # fmt: skip

    fitting = [p["new_at"] for p in hit["postings"] if any(fits(w) for w in p["where"] or [[]])]
    return min(fitting) if fitting else hit["new_at"]  # a place can also match through a region, such as EMEA
