from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, Response
from fastapi.staticfiles import StaticFiles

from app.core.config import SITE_NAME
from app.core.db import make_pool
from app.normalize.gazetteer import gazetteer
from app.search.backend import Meilisearch
from app.traffic import Traffic, page_name
from app.web import access
from app.web.routes import router, templates


@asynccontextmanager
async def lifespan(app: FastAPI):
    gazetteer()  # load once, before the first request
    app.state.places = None
    app.state.search = Meilisearch()
    async with make_pool() as pool:
        app.state.pool = pool
        app.state.traffic = Traffic(pool)
        yield
    await app.state.search.aclose()


app = FastAPI(title=SITE_NAME, lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
app.mount("/static", StaticFiles(directory=Path(__file__).parent / "web" / "static"), name="static")
app.include_router(router)


@app.middleware("http")
async def visitors_from_the_internet(request: Request, call_next) -> Response:
    if not access.from_internet(request):
        return await call_next(request)
    if refused := access.turn_away(request):
        return refused
    response = await call_next(request)
    page = page_name(request.url.path)
    if page and request.method == "GET" and response.status_code == 200 and access.signed_in(request):
        part = "hx-request" in request.headers
        request.app.state.traffic.visit(access.visitor_ip(request), request.headers.get("user-agent", "")[:300],
                                        None if part else page, getattr(request.state, "searched", None))  # fmt: skip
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
