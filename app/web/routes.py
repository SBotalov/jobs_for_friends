import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Any
from urllib.parse import urlsplit

from fastapi import APIRouter, Form, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates
from jinja2 import Environment, FileSystemLoader
from pydantic import ValidationError

from app.catalog.schedule import CURRENT_INTERVAL
from app.core.config import SITE_NAME, settings
from app.feedback import MAX_LENGTH, TooMany, save
from app.normalize.gazetteer import REMOTE_ID, ZONES, Place, fold, gazetteer
from app.search import query as sq
from app.search.backend import SearchUnavailable
from app.search.documents import build
from app.search.query import SearchQuery
from app.traffic import report
from app.web import access

router = APIRouter(default_response_class=HTMLResponse)
templates = Jinja2Templates(
    env=Environment(loader=FileSystemLoader(Path(__file__).parent / "templates"), autoescape=True,
                    trim_blocks=True, lstrip_blocks=True)
)  # fmt: skip
LISTS = ("zone", "workplace", "level", "type", "company")
COMPANY_PAGE = 50
MAX_FOUND = 500  # companies listed for one search


def ago(value: datetime | int | None) -> str:
    """'3 hours ago', '2 days ago', then a plain date."""
    if value is None:
        return "not yet"
    when = value if isinstance(value, datetime) else datetime.fromtimestamp(value, UTC)
    seconds = (datetime.now(UTC) - when).total_seconds()
    if seconds < 3600:
        n, unit = max(1, int(seconds // 60)), "minute"
    elif seconds < 86_400:
        n, unit = int(seconds // 3600), "hour"
    elif seconds < 7 * 86_400:
        n, unit = int(seconds // 86_400), "day"
    else:
        return f"{when.day} {when:%b %Y}"
    return f"{n} {unit}{'s' if n > 1 else ''} ago"


def headline(total: int, place: Place | None) -> str:
    """'1 job in Berlin, Germany', '1,650 remote jobs'"""
    jobs = "job" if total == 1 else "jobs"
    if place and place.id == REMOTE_ID:
        return f"{total:,} remote {jobs}"
    return f"{total:,} {jobs}" + (f" in {place_phrase(place)}" if place else "")


def place_phrase(place: Place) -> str:
    """'Berlin, Germany', but 'the United States'"""
    the = ("United", "European", "Netherlands", "Philippines", "Nordics", "Americas", "Isle", "Bahamas", "Maldives")
    return f"the {place.label}" if place.kind in ("country", "region") and place.name.startswith(the) else place.label


def scope_label(code: str) -> str:
    if code == "WORLD":
        return "anywhere"
    gaz = gazetteer()
    if code in gaz.countries:
        return gaz.countries[code].name
    place = sq.place_by_slug(code)
    return place.name if place else code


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


templates.env.filters |= {"ago": ago, "scope": scope_label, "n": lambda v: f"{v:,}", "headline": headline}
templates.env.globals |= {
    "SITE_NAME": SITE_NAME, "MAX_FEEDBACK": MAX_LENGTH, "ZONES": ZONES, "WORKPLACES": sq.WORKPLACES, "LEVELS": sq.LEVELS, "TYPES": sq.TYPES, "POSTED": sq.POSTED, "SORTS": sq.SORTS,
    "asset_version": str(int(max(f.stat().st_mtime for f in (Path(__file__).parent / "static").iterdir()))),
}  # fmt: skip


@router.get("/")
async def home() -> Response:
    return RedirectResponse("/jobs", 302)


@router.get("/jobs")
async def jobs(request: Request, near: Annotated[str | None, Query(max_length=120)] = None) -> Response:
    params = request.query_params
    raw = {k: params.getlist(k) if k in LISTS else params[k] for k in SearchQuery.model_fields if params.get(k)}
    try:
        query = SearchQuery.model_validate(raw)
    except ValidationError as exc:  # a mangled link: keep what is valid instead of failing
        bad = {e["loc"][0] for e in exc.errors()}
        query = SearchQuery.model_validate({k: v for k, v in raw.items() if k not in bad})

    place = sq.place_by_slug(query.place) if query.place else None
    unknown_place = None
    if near is not None and not (place and near.strip() == place.label):  # the place box was edited
        place = sq.typed_place(near.strip()) if near.strip() else None
        unknown_place = near.strip() if near.strip() and not place else None
    query.place = place.slug if place else ""
    request.state.searched = (query.q, place.label if place else "")  # for the anonymous counts

    htmx = "hx-request" in request.headers
    url = query.url(page=query.page)
    here = request.url.path + (f"?{request.url.query}" if request.url.query else "")
    if not htmx and not unknown_place and here != url:
        return RedirectResponse(url, 302)

    app = request.app.state
    try:
        result = await sq.search(app.search, query, place)
    except SearchUnavailable:
        return templates.TemplateResponse(request, "down.html", {}, status_code=503)
    async with app.pool.connection() as conn:
        slugs = list(dict.fromkeys([*query.company, *list(result.facets["company"])[:12]]))
        rows = await (await conn.execute("SELECT slug, name FROM company WHERE slug = ANY(%s)", (slugs,))).fetchall()
    names = {r["slug"]: r["name"] for r in rows}
    gaz = gazetteer()
    countries = sorted(result.facets["countries"].items(), key=lambda c: -c[1])[:10]
    context = {
        "query": query, "place": place, "unknown_place": unknown_place, "result": result,
        "cards": [card(h, place, query.zone) for h in result.hits], "company_names": names,
        "company_options": [s for s in slugs if s in names],
        "countries": [(gaz.countries[c], n) for c, n in countries if c in gaz.countries],
    }  # fmt: skip
    headers = {"HX-Push-Url": url} if htmx else None
    return templates.TemplateResponse(request, "jobs.html", context, headers=headers)


@router.get("/fragments/places")
async def places(request: Request, near: str = "") -> Response:
    """Suggestions for the place box: places that have jobs now, biggest first."""
    key = fold(near)
    found = [label for label, folded in await _places_with_jobs(request.app.state) if key and key in folded]
    found.sort(key=lambda label: not fold(label).startswith(key))
    return templates.TemplateResponse(request, "places.html", {"labels": found[:12]})


@router.get("/companies")
async def companies(request: Request, q: Annotated[str, Query(max_length=100)] = "",
                    letter: Annotated[str, Query(max_length=5)] = "A") -> Response:  # fmt: skip
    """One letter at a time, or every company whose name contains `q`."""
    async with request.app.state.pool.connection() as conn:
        rows = await (await conn.execute(
            """SELECT slug, name, active_job_count AS jobs FROM company
               WHERE status = 'active' AND active_job_count > 0 AND lower(name) LIKE %s ORDER BY lower(name), id""",
            (f"%{q.lower().replace('%', '').replace('_', '')}%",),
        )).fetchall()  # fmt: skip
    letters: dict[str, list[dict]] = {}
    for r in rows:
        first = fold(r["name"])[:1].upper()
        letters.setdefault(first if "A" <= first <= "Z" else "other", []).append(r)
    shown = rows[:MAX_FOUND] if q else letters.get(letter, [])
    tabs = sorted(letters, key=lambda x: (x == "other", x))
    return templates.TemplateResponse(request, "companies.html", {
        "companies": shown, "total": len(rows), "tabs": [] if q else tabs, "letter": letter, "q": q,
    })  # fmt: skip


@router.get("/companies/{slug}")
async def company(request: Request, slug: str, page: Annotated[int, Query(ge=1, le=200)] = 1) -> Response:
    """Rendered from Postgres, so it keeps working when search is down."""
    async with request.app.state.pool.connection() as conn:
        row = await (await conn.execute(
            "SELECT id, slug, name, active_job_count FROM company WHERE slug = %s AND status = 'active'", (slug,)
        )).fetchone()  # fmt: skip
        if not row:
            raise HTTPException(404)
        ids = [r["id"] for r in await (await conn.execute(
            """SELECT c.id FROM dedup_cluster c JOIN job_posting j ON j.cluster_id = c.id AND j.status = 'active'
               WHERE c.company_id = %s GROUP BY c.id ORDER BY max(j.posted_at) DESC NULLS LAST, c.id DESC""", (row["id"],)
        )).fetchall()]  # fmt: skip
        shown = ids[(page - 1) * COMPANY_PAGE : page * COMPANY_PAGE]
        docs = {d["id"]: d for d in await build(conn, shown)}
        boards = await (await conn.execute(
            """SELECT s.name, t.source_id, t.external_key, t.last_success_at FROM crawl_target t JOIN source s ON s.id = t.source_id
               WHERE t.company_id = %s ORDER BY t.active_job_count DESC""", (row["id"],)
        )).fetchall()  # fmt: skip
        countries = await (await conn.execute(
            """SELECT p.country_code AS code, count(DISTINCT j.id) AS jobs FROM job_posting j
               JOIN job_posting_location l ON l.job_id = j.id JOIN place p ON p.id = l.place_id
               WHERE j.company_id = %s AND j.status = 'active' AND p.country_code IS NOT NULL
               GROUP BY 1 ORDER BY 2 DESC LIMIT 8""", (row["id"],)
        )).fetchall()  # fmt: skip
    gaz = gazetteer()
    return templates.TemplateResponse(request, "company.html", {
        "company": row, "cards": [card(docs[i]) for i in shown if i in docs], "boards": boards,
        "groups": len(ids), "page": page, "pages": max(1, -(-len(ids) // COMPANY_PAGE)),
        "countries": [(gaz.countries[c["code"]], c["jobs"]) for c in countries],
    })  # fmt: skip


@router.get("/feedback")
async def feedback_form(request: Request, sent: bool = False) -> Response:
    """Works on its own without JavaScript; otherwise the same form opens as a window on the current page."""
    came_from = urlsplit(request.headers.get("referer", ""))
    page = came_from.path + (f"?{came_from.query}" if came_from.query else "") if came_from.netloc == request.url.netloc else ""
    return templates.TemplateResponse(request, "feedback.html", {"sent": sent, "page": page})


@router.post("/feedback")
async def send_feedback(request: Request, message: Annotated[str, Form()] = "", page: Annotated[str, Form()] = "") -> Response:
    if request.headers.get("sec-fetch-site", "same-origin") not in ("same-origin", "none"):
        raise HTTPException(403)  # a form on another website
    message = message.replace("\r\n", "\n").replace("\x00", "").strip()
    page = page if page.startswith("/") and len(page) <= 500 else ""
    error = None
    if not message:
        error = "Please type a message first."
    elif len(message) > MAX_LENGTH:
        error = f"Please keep it under {MAX_LENGTH:,} characters. This is {len(message):,}."
    else:
        try:
            async with request.app.state.pool.connection() as conn:
                await save(conn, message, page or None)
        except TooMany:
            error = "There have been a lot of messages in the last hour. Please try again later."
    htmx = "hx-request" in request.headers
    if not error and not htmx:
        return RedirectResponse("/feedback?sent=1", 303)
    context = {"sent": not error, "error": error, "message": message, "page": page}
    # htmx only shows successful responses, so the error text goes out as one
    return templates.TemplateResponse(request, "feedback.html", context, status_code=422 if error and not htmx else 200)


@router.get("/sources")
async def sources(request: Request) -> Response:
    async with request.app.state.pool.connection() as conn:
        rows = await (await conn.execute(
            """SELECT s.name, s.terms_url, count(t.id) AS boards, sum(t.active_job_count) AS jobs FROM source s
               JOIN crawl_target t ON t.source_id = s.id AND t.active_job_count > 0 GROUP BY s.id ORDER BY jobs DESC"""
        )).fetchall()  # fmt: skip
        every = (await (await conn.execute(f"SELECT {CURRENT_INTERVAL} AS t")).fetchone())["t"]
    hours = round(every.total_seconds() / 3600)
    context = {"sources": rows, "user_agent": settings().user_agent, "hours": hours}
    return templates.TemplateResponse(request, "sources.html", context)


async def _places_with_jobs(state) -> list[tuple[str, str]]:
    """Labels of every place with open jobs, with the states and countries they lie in. Refreshed every 10 minutes."""
    if state.places and time.monotonic() - state.places[0] < 600:
        return state.places[1]
    async with state.pool.connection() as conn:
        rows = await (await conn.execute(
            """SELECT l.place_id, count(*) AS n FROM job_posting_location l JOIN job_posting j ON j.id = l.job_id
               WHERE j.status = 'active' AND l.place_id IS NOT NULL GROUP BY 1"""
        )).fetchall()  # fmt: skip
    gaz, counts = gazetteer(), {}
    for r in rows:
        p = gaz.by_id.get(r["place_id"])
        while p:
            counts[p.label] = counts.get(p.label, 0) + r["n"]
            p = gaz.by_id.get(p.parent_id) if p.parent_id else None
    labels = [(label, fold(label)) for label, _ in sorted(counts.items(), key=lambda c: -c[1])]
    state.places = (time.monotonic(), labels)
    return labels


@router.get("/login")
async def login_form(request: Request, next: Annotated[str, Query(max_length=1000)] = "/jobs") -> Response:
    to = access.safe_next(next)
    if not access.from_internet(request) or access.signed_in(request):
        return RedirectResponse(to, 303)
    return templates.TemplateResponse(request, "login.html", {"next": to, "error": None})


@router.post("/login")
async def login(request: Request, password: Annotated[str, Form(max_length=200)] = "",
                next: Annotated[str, Form(max_length=1000)] = "/jobs") -> Response:  # fmt: skip
    to = access.safe_next(next)
    if not access.attempts.allow(access.visitor_ip(request)):
        error, status = "Too many attempts. Please try again in 15 minutes.", 429
    elif not access.right_password(password):
        error, status = "That password isn't right.", 401
    else:
        response = RedirectResponse(to, 303)
        response.set_cookie(access.COOKIE, access.new_session(), max_age=access.SIGNED_IN_FOR, httponly=True, secure=True,
                            samesite="lax")  # fmt: skip
        return response
    return templates.TemplateResponse(request, "login.html", {"next": to, "error": error}, status_code=status)


@router.get("/robots.txt")
async def robots() -> Response:
    return Response("User-agent: *\nDisallow: /\n", media_type="text/plain")


@router.post("/click/{company}")
async def click(request: Request, company: str) -> Response:
    """app.js reports that a job was opened. Only the company is counted."""
    if access.from_internet(request):
        request.app.state.traffic.click(company)
    return Response(status_code=204)


@router.get("/stats")
async def stats(request: Request) -> Response:
    """Only for the owner: visitors from the internet are turned away before this (access.OWNER_ONLY)."""
    async with request.app.state.pool.connection() as conn:
        return templates.TemplateResponse(request, "stats.html", await report(conn))
