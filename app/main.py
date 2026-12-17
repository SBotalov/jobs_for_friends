from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, Response
from fastapi.staticfiles import StaticFiles

from app.accounts import Telegram
from app.bot import Bot
from app.core.config import SITE_NAME, settings
from app.core.db import make_pool
from app.normalize.gazetteer import gazetteer
from app.search.backend import Meilisearch
from app.traffic import Traffic, page_name
from app.web import access
from app.web.admin_routes import router as admin_router
from app.web.routes import router, templates
from app.web.search_routes import router as search_router


@asynccontextmanager
async def lifespan(app: FastAPI):
    gazetteer()  # load once, before the first request
    app.state.places = None
    app.state.search = Meilisearch()
    app.state.telegram = Telegram()
    app.state.bot = Bot(settings().telegram_bot_token)
    async with make_pool() as pool:
        app.state.pool = pool
        app.state.traffic = Traffic(pool)
        yield
    await app.state.search.aclose()
    await app.state.telegram.aclose()
    await app.state.bot.aclose()


app = FastAPI(title=SITE_NAME, lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
app.mount("/static", StaticFiles(directory=Path(__file__).parent / "web" / "static"), name="static")
app.include_router(router)
app.include_router(search_router)
app.include_router(admin_router)


@app.middleware("http")
async def visitors_from_the_internet(request: Request, call_next) -> Response:
    request.state.user, request.state.signed_in = None, False
    request.state.is_admin = not access.from_internet(request)  # on this server or through the tunnel, it's the owner
    if request.state.is_admin:
        return await call_next(request)
    if refused := await access.turn_away(request):
        return refused
    response = await call_next(request)
    page = page_name(request.url.path)
    if page and request.method == "GET" and response.status_code == 200 and request.state.signed_in:
        part = "hx-request" in request.headers
        request.app.state.traffic.visit(access.visitor_ip(request), request.headers.get("user-agent", "")[:300],
                                        None if part else page, getattr(request.state, "searched", None))  # fmt: skip
    if request.state.user:  # the Back button asks again, so a job that was just saved doesn't look unsaved
        response.headers["Cache-Control"] = "no-store"
    return response


@app.middleware("http")
async def security_headers(request: Request, call_next) -> Response:
    response = await call_next(request)
    response.headers["Content-Security-Policy"] = (
        "default-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; frame-ancestors 'none'; base-uri 'none'"
    )
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    return response


@app.exception_handler(404)
async def not_found(request: Request, _: HTTPException) -> Response:
    return templates.TemplateResponse(request, "404.html", {}, status_code=404)


@app.get("/healthz")
async def healthz(request: Request) -> JSONResponse:
    async with request.app.state.pool.connection() as conn:
        await conn.execute("SELECT 1")
    return JSONResponse({"ok": True})
