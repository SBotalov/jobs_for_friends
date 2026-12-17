import hmac
import logging
import secrets
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Any, Literal
from urllib.parse import quote, unquote, urlsplit

from fastapi import APIRouter, Form, HTTPException, Query, Request
from fastapi import Path as PathParam
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates
from jinja2 import Environment, FileSystemLoader

from app import accounts, my_jobs, my_searches
from app.catalog.schedule import CURRENT_INTERVAL
from app.core.config import SITE_NAME, settings
from app.feedback import MAX_LENGTH, TooMany, save
from app.normalize.gazetteer import REMOTE_ID, ZONES, Place, fold, gazetteer
from app.search import query as sq
from app.search.backend import SearchUnavailable
from app.search.documents import build, card
from app.search.query import SearchQuery
from app.traffic import report
from app.web import access

log = logging.getLogger("uvicorn.error")
router = APIRouter(default_response_class=HTMLResponse)
templates = Jinja2Templates(
    env=Environment(loader=FileSystemLoader(Path(__file__).parent / "templates"), autoescape=True,
                    trim_blocks=True, lstrip_blocks=True)
)  # fmt: skip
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
    return f"{total:,} {jobs}" + (f" in {sq.place_phrase(place)}" if place else "")


def scope_label(code: str) -> str:
    if code == "WORLD":
        return "anywhere"
    gaz = gazetteer()
    if code in gaz.countries:
        return gaz.countries[code].name
    place = sq.place_by_slug(code)
    return place.name if place else code


def marked(cards: list[dict[str, Any]], mine: dict[int, my_jobs.Mark] | None) -> list[dict[str, Any]]:
    """Tells each card what this visitor did with it. A new mark goes to the posting the card links to; an earlier one
    stays with its own posting. Without an account (None) the cards get no buttons."""
    for c in cards if mine is not None else ():
        m = mine.get(c["id"])
        if m is None or all(p["id"] != m.job_id for p in c["postings"]):
            m = my_jobs.Mark(c["main"]["id"], m.state if m else "", None)
        c["mark"] = m
    return cards


def came_from(request: Request) -> str:
    """The page of this site that the visitor was on, or nothing."""
    page = urlsplit(request.headers.get("referer", ""))
    return page.path + (f"?{page.query}" if page.query else "") if page.netloc == request.url.netloc else ""


templates.env.filters |= {"ago": ago, "scope": scope_label, "n": lambda v: f"{v:,}", "headline": headline}
templates.env.globals |= {
    "SITE_NAME": SITE_NAME, "MAX_FEEDBACK": MAX_LENGTH, "MAX_MARKS": my_jobs.MAX_MARKS, "STATES": my_jobs.STATES, "settings": settings,
    "MAX_SEARCHES": my_searches.MAX_SEARCHES, "MAX_NAME": my_searches.MAX_NAME,
    "ZONES": ZONES, "WORKPLACES": sq.WORKPLACES, "LEVELS": sq.LEVELS, "TYPES": sq.TYPES, "POSTED": sq.POSTED, "SORTS": sq.SORTS,
    "asset_version": str(int(max(f.stat().st_mtime for f in (Path(__file__).parent / "static").iterdir()))),
}  # fmt: skip


@router.get("/")
async def home() -> Response:
    return RedirectResponse("/jobs", 302)


@router.get("/jobs")
async def jobs(request: Request, near: Annotated[str | None, Query(max_length=120)] = None) -> Response:
    query = sq.read(request.query_params)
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

    app, user = request.app.state, request.state.user
    mine, saved = None, None
    if user:
        async with app.pool.connection() as conn:
            mine = await my_jobs.marks(conn, user["id"])
            saved = await my_searches.find(conn, user["id"], query)
    try:
        result = await sq.search(app.search, query, place, my_jobs.left_out(mine or {}))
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
        "cards": marked([card(h, place, query.zone) for h in result.hits], mine), "company_names": names,
        "company_options": [s for s in slugs if s in names], "saved": saved, "save_query": my_searches.canonical(query),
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
               WHERE c.company_id = %s GROUP BY c.id
               ORDER BY max(GREATEST(j.posted_at, j.refreshed_at)) DESC NULLS LAST, c.id DESC""", (row["id"],)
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
        mine = await my_jobs.marks(conn, request.state.user["id"]) if request.state.user else None
    gaz = gazetteer()
    return templates.TemplateResponse(request, "company.html", {
        "company": row, "cards": marked([card(docs[i]) for i in shown if i in docs], mine), "boards": boards,
        "groups": len(ids), "page": page, "pages": max(1, -(-len(ids) // COMPANY_PAGE)),
        "countries": [(gaz.countries[c["code"]], c["jobs"]) for c in countries],
    })  # fmt: skip


@router.get("/my-jobs")
async def my_jobs_page(request: Request, state: str = "saved", page: Annotated[int, Query(ge=1, le=200)] = 1) -> Response:
    if not request.state.user:
        return RedirectResponse("/jobs", 303)
    state = state if state in my_jobs.STATES else "saved"
    async with request.app.state.pool.connection() as conn:
        counts = await my_jobs.counts(conn, request.state.user["id"])
        cards = await my_jobs.cards(conn, request.state.user["id"], state, page)
    for c in cards:
        if c["closed"] and c["open_again"] and c["company_slug"]:
            c["again_url"] = SearchQuery(q=c["main"]["title"][:200], company=[c["company_slug"]]).url()
    return templates.TemplateResponse(request, "my_jobs.html", {
        "cards": cards, "counts": counts, "state": state, "page": page, "pages": max(1, -(-counts[state] // my_jobs.PER_PAGE)),
    })  # fmt: skip


@router.post("/jobs/{job_id}/mark")
async def mark_job(request: Request, job_id: Annotated[int, PathParam(ge=1, lt=2**63)],
                   state: Annotated[Literal["saved", "applied", "hidden", "none"], Form()]) -> Response:  # fmt: skip
    """The buttons on a card. htmx gets the buttons back in their new state; without JavaScript the page loads again."""
    if not access.from_this_site(request) or not request.state.user:
        raise HTTPException(403)
    state = "" if state == "none" else state
    full = False
    try:
        async with request.app.state.pool.connection() as conn:
            known = await my_jobs.mark(conn, request.state.user["id"], job_id, state or None)
    except my_jobs.TooMany:
        known, full = True, True
    if "hx-request" not in request.headers:
        return RedirectResponse(access.safe_next(came_from(request) or "/my-jobs"), 303)
    context = {"job": job_id, "state": "" if full else state, "gone": not known, "full": full}
    return templates.TemplateResponse(request, "marks.html", context)


@router.get("/feedback")
async def feedback_form(request: Request, sent: bool = False) -> Response:
    """Works on its own without JavaScript; otherwise the same form opens as a window on the current page."""
    return templates.TemplateResponse(request, "feedback.html", {"sent": sent, "page": came_from(request)})


@router.post("/feedback")
async def send_feedback(request: Request, message: Annotated[str, Form()] = "", page: Annotated[str, Form()] = "") -> Response:
    if not access.from_this_site(request):
        raise HTTPException(403)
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
    context = {"sources": rows, "user_agent": settings().user_agent, "hours": hours,
               "telegram": settings().has_telegram}  # fmt: skip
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


STARTED, STARTED_FOR = "login", 600  # a cookie that lives only between our login page and the way back from Telegram
NOT_FINISHED = "Signing in with Telegram didn't work. Please try again."


def login_page(request: Request, to: str, error: str | None = None, status: int = 200) -> Response:
    context = {"next": to, "error": error, "telegram": settings().has_telegram,
               "password": settings().has_password or not settings().has_telegram}  # fmt: skip
    return templates.TemplateResponse(request, "login.html", context, status_code=status)


def keep_signed_in(response: Response, cookie: str, value: str) -> Response:
    response.set_cookie(cookie, value, max_age=access.SIGNED_IN_FOR, httponly=True, secure=True, samesite="lax")
    return response


@router.get("/login")
async def login_form(request: Request, next: Annotated[str, Query(max_length=1000)] = "/jobs") -> Response:
    to = access.safe_next(next)
    if not access.from_internet(request) or request.state.signed_in:
        return RedirectResponse(to, 303)
    return login_page(request, to)


@router.post("/login")
async def login(request: Request, password: Annotated[str, Form(max_length=200)] = "",
                next: Annotated[str, Form(max_length=1000)] = "/jobs") -> Response:  # fmt: skip
    to = access.safe_next(next)
    if not access.attempts.allow(access.visitor_ip(request)):
        return login_page(request, to, "Too many attempts. Please try again in 15 minutes.", 429)
    if not access.right_password(password):
        return login_page(request, to, "That password isn't right.", 401)
    return keep_signed_in(RedirectResponse(to, 303), access.COOKIE, access.new_session())


@router.post("/login/telegram")
async def login_with_telegram(request: Request, next: Annotated[str, Form(max_length=1000)] = "/jobs") -> Response:
    """Sends the visitor to Telegram. The cookie proves, on the way back, that the same browser started here."""
    if not access.from_internet(request) or not settings().has_telegram:
        raise HTTPException(404)
    to = quote(access.safe_next(next), safe="")
    state, verifier = secrets.token_urlsafe(24), secrets.token_urlsafe(48)
    response = RedirectResponse(accounts.authorization_url(state, verifier), 303)
    response.set_cookie(STARTED, f"{state}.{verifier}.{to if len(to) < 3000 else ''}", max_age=STARTED_FOR, path="/login",
                        httponly=True, secure=True, samesite="lax")  # fmt: skip
    return response


@router.get(accounts.CALLBACK)
async def back_from_telegram(request: Request, code: Annotated[str, Query(max_length=4000)] = "",
                             state: Annotated[str, Query(max_length=200)] = "") -> Response:  # fmt: skip
    if not access.from_internet(request) or not settings().has_telegram:
        raise HTTPException(404)
    started, verifier, to = (request.cookies.get(STARTED, "").split(".", 2) + ["", ""])[:3]
    to = access.safe_next(unquote(to))
    if not started or not verifier or not hmac.compare_digest(started.encode(), state.encode()) or not code:
        response = login_page(request, to, NOT_FINISHED, 400)  # cancelled, too slow, or begun in another browser
    elif not access.telegram_attempts.allow(access.visitor_ip(request)):
        response = login_page(request, to, "Too many attempts. Please try again in 15 minutes.", 429)
    else:
        try:
            person = await request.app.state.telegram.who(code, verifier)
        except accounts.TelegramError as exc:
            log.warning("a sign-in with Telegram failed: %s", exc)
            response = login_page(request, to, NOT_FINISHED, 502)
        else:
            async with request.app.state.pool.connection() as conn:
                token = await accounts.sign_in(conn, person)
            response = keep_signed_in(RedirectResponse(to, 303), access.ACCOUNT_COOKIE, token)
    response.delete_cookie(STARTED, path="/login", httponly=True, secure=True, samesite="lax")
    return response


@router.get("/account")
async def account(request: Request) -> Response:
    if not request.state.user:
        return RedirectResponse("/jobs", 303)
    return templates.TemplateResponse(request, "account.html", {"user": request.state.user})


def goodbye() -> Response:
    response = RedirectResponse("/login", 303)
    for cookie in (access.ACCOUNT_COOKIE, access.COOKIE):
        response.delete_cookie(cookie, httponly=True, secure=True, samesite="lax")
    return response


@router.post("/logout")
async def logout(request: Request) -> Response:
    if not access.from_this_site(request):
        raise HTTPException(403)
    async with request.app.state.pool.connection() as conn:
        await accounts.sign_out(conn, request.cookies.get(access.ACCOUNT_COOKIE, ""))
    return goodbye()


@router.post("/account/delete")
async def delete_account(request: Request) -> Response:
    if not access.from_this_site(request):
        raise HTTPException(403)
    if request.state.user:
        async with request.app.state.pool.connection() as conn:
            await accounts.delete(conn, request.state.user["id"])
    return goodbye()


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
