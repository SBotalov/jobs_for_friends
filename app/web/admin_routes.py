"""The owner's Admin tab. access.py decides who the owner is; everyone else gets the ordinary "not found" page."""

from datetime import UTC, datetime

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from app import admin
from app.traffic import report
from app.web.routes import templates


async def owner(request: Request) -> None:
    if not request.state.is_admin:
        raise HTTPException(404)


router = APIRouter(default_response_class=HTMLResponse, dependencies=[Depends(owner)])


def since(when: datetime) -> str:
    return f"{admin.span(datetime.now(UTC) - when)} ago"


def until(when: datetime) -> str:
    left = when - datetime.now(UTC)
    return f"in {admin.span(left)}" if left.total_seconds() >= 1 else "now"


templates.env.filters |= {
    "span": admin.span,
    "since": since,
    "until": until,
    "day": lambda d: f"{d.day} {d:%b}",
    "utc": lambda t: f"{t:%H:%M} UTC",
}


def show(request: Request, template: str, context: dict) -> Response:
    context = {"now": datetime.now(UTC), "scale": admin.scale} | context
    return templates.TemplateResponse(request, template, context, headers={"Cache-Control": "no-store"})


@router.get("/admin")
async def crawler(request: Request) -> Response:
    async with request.app.state.pool.connection() as conn:
        return show(request, "admin_crawler.html", await admin.crawler(conn))


@router.get("/admin/visitors")
async def visitors(request: Request) -> Response:
    async with request.app.state.pool.connection() as conn:
        counted = await report(conn)
        while len(counted["daily"]) > 2 and not counted["daily"][-1]["visitors"]:  # the days before counting started
            counted["daily"].pop()
        return show(request, "admin_visitors.html", counted | {"people": await admin.people(conn)})


@router.get("/stats")
async def stats() -> Response:
    """Where the visitor counts were before the Admin tab."""
    return RedirectResponse("/admin/visitors", 303)
