"""Saved searches: the button on the results, the page My searches, and the new jobs of one search."""

from datetime import UTC, datetime
from typing import Annotated, Literal

from fastapi import APIRouter, Form, HTTPException, Query, Request
from fastapi import Path as PathParam
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from app import my_jobs, my_searches
from app.bot import BotError, Unreachable
from app.core.config import settings
from app.search.backend import SearchUnavailable
from app.web import access
from app.web.routes import came_from, marked, templates

router = APIRouter(default_response_class=HTMLResponse)
SearchId = Annotated[int, PathParam(ge=1, lt=2**63)]
switching = access.Limiter(20, 3600)  # each time an alert is turned on, the bot writes to that person


def person(request: Request) -> dict:
    """Who sent this form. Only signed-in people have searches, and only this site may send their forms."""
    if not access.from_this_site(request) or not request.state.user:
        raise HTTPException(403)
    return request.state.user


def answer(request: Request, template: str, context: dict) -> Response:
    """htmx gets the changed part; without JavaScript the page loads again."""
    if "hx-request" in request.headers:
        return templates.TemplateResponse(request, template, context)
    return RedirectResponse(access.safe_next(came_from(request) or "/my-searches"), 303)


@router.get("/my-searches")
async def page(request: Request) -> Response:
    if not (user := request.state.user):
        return RedirectResponse("/jobs", 303)
    async with request.app.state.pool.connection() as conn:
        searches = await my_searches.mine(conn, user["id"])
        mine = await my_jobs.marks(conn, user["id"])
    try:
        wanted = [(s, int(s["seen_at"].timestamp())) for s in searches]
        new = await my_searches.new_jobs(request.app.state.search, wanted, my_jobs.left_out(mine))
    except SearchUnavailable:
        new = [None] * len(searches)
    rows = [s | {"new": n, "new_url": my_searches.new_jobs_path(s["id"], int(s["seen_at"].timestamp()))}
            for s, n in zip(searches, new, strict=True)]  # fmt: skip
    bot = await request.app.state.bot.name() if user["unreachable_at"] and settings().has_alerts else ""
    return templates.TemplateResponse(
        request, "my_searches.html", {"searches": rows, "bot": bot, "unreachable": user["unreachable_at"]}
    )


@router.get("/searches/{search_id}")
async def new_jobs(request: Request, search_id: SearchId, since: Annotated[int | None, Query(ge=0, lt=2**32)] = None) -> Response:
    """The jobs that are new since a moment, which is in the address so that loading the page again shows the same ones."""
    if not (user := request.state.user):
        raise HTTPException(404)
    app = request.app.state
    async with app.pool.connection() as conn:
        if not (saved := await my_searches.get(conn, user["id"], search_id)):
            raise HTTPException(404)
        mine = await my_jobs.marks(conn, user["id"])
    if since is None:
        return RedirectResponse(my_searches.new_jobs_path(search_id, int(saved["seen_at"].timestamp())), 303)
    try:
        [new] = await my_searches.new_jobs(app.search, [(saved, since)], my_jobs.left_out(mine))
    except SearchUnavailable:
        return templates.TemplateResponse(request, "down.html", {}, status_code=503)
    async with app.pool.connection() as conn:
        await my_searches.looked(conn, search_id)
    return templates.TemplateResponse(request, "new_jobs.html", {
        "search": saved, "new": new, "cards": marked(new.cards, mine), "since": datetime.fromtimestamp(since, UTC),
    })  # fmt: skip


@router.post("/searches")
async def save(request: Request, query: Annotated[str, Form(max_length=3000)]) -> Response:
    user = person(request)
    asked, _ = my_searches.understand(query)
    if not my_searches.canonical(asked):
        raise HTTPException(422)  # every job there is
    saved = None
    try:
        async with request.app.state.pool.connection() as conn:
            saved = await my_searches.save(conn, user["id"], asked)
    except my_searches.TooMany:
        pass
    return answer(request, "save_search.html", {"saved": saved, "full": saved is None, "save_query": query})


@router.post("/searches/{search_id}/alert")
async def alert(request: Request, search_id: SearchId, state: Annotated[Literal["on", "off"], Form()]) -> Response:
    user, app, problem, bot = person(request), request.app.state, "", ""
    if not settings().has_alerts:
        raise HTTPException(404)
    async with app.pool.connection() as conn:
        if not (saved := await my_searches.get(conn, user["id"], search_id)):
            raise HTTPException(404)
    if state == "on" and not switching.allow(str(user["id"])):
        problem = "You turned alerts on many times in the last hour. Please try again later."
    elif state == "on":
        try:
            await my_searches.confirm(app.bot, user["telegram_id"], saved)
        except Unreachable:
            problem, bot = "unreachable", await app.bot.name()
            async with app.pool.connection() as conn:
                await my_searches.set_reachable(conn, user["id"], False)
        except BotError:
            problem = "Telegram didn't answer. Please try again."
    if not problem:
        async with app.pool.connection() as conn:
            await my_searches.switch_alert(conn, user["id"], search_id, state == "on")
            if state == "on":
                await my_searches.set_reachable(conn, user["id"], True)
            saved = await my_searches.get(conn, user["id"], search_id)
    return answer(request, "alert.html", {"saved": saved, "problem": problem, "bot": bot})


@router.post("/searches/{search_id}/name")
async def rename(request: Request, search_id: SearchId, name: Annotated[str, Form(max_length=500)] = "") -> Response:
    user = person(request)
    async with request.app.state.pool.connection() as conn:
        await my_searches.rename(conn, user["id"], search_id, name)
    return RedirectResponse("/my-searches", 303)


@router.post("/searches/{search_id}/delete")
async def delete(request: Request, search_id: SearchId) -> Response:
    user = person(request)
    async with request.app.state.pool.connection() as conn:
        await my_searches.delete(conn, user["id"], search_id)
    return RedirectResponse("/my-searches", 303)
