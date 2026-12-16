"""Who may come in from the internet: people with the shared password, at a reasonable pace.

Visitors from the internet arrive through a Unix socket (app/serve.py), and only those connections have no client address.
So the difference between them and the owner can't be faked with a header.
"""

import hmac
import re
import time
from collections import deque
from urllib.parse import quote

from fastapi import Request
from fastapi.responses import PlainTextResponse, RedirectResponse, Response

from app.core.config import settings

COOKIE, SIGNED_IN_FOR = "session", 90 * 86_400
WITHOUT_LOGIN = ("/login", "/robots.txt", "/static/")
OWNER_ONLY = ("/stats", "/healthz")


class Limiter:
    """At most `limit` requests per `seconds` for each visitor. Kept in memory, so a restart forgets it."""

    def __init__(self, limit: int, seconds: float):
        self.limit, self.seconds = limit, seconds
        self._seen: dict[str, deque[float]] = {}

    def allow(self, who: str) -> bool:
        now = time.monotonic()
        if len(self._seen) > 10_000:
            self._seen = {k: v for k, v in self._seen.items() if v and v[-1] > now - self.seconds}
        times = self._seen.setdefault(who, deque())
        while times and times[0] <= now - self.seconds:
            times.popleft()
        if len(times) >= self.limit:
            return False
        times.append(now)
        return True


requests = Limiter(300, 60)  # the search box sends up to three a second while someone types
attempts = Limiter(10, 900)


def from_internet(request: Request) -> bool:
    return request.client is None


def visitor_ip(request: Request) -> str:
    """The last address in the list is the one our own proxy added. Anything before it was sent by the visitor."""
    return request.headers.get("x-forwarded-for", "").rpartition(",")[2].strip() or "unknown"


def right_password(typed: str) -> bool:
    def plain(text: str) -> bytes:  # phones like to add capitals and spaces
        return re.sub(r"[\W_]+", "", text).lower().encode()

    return settings().is_public and hmac.compare_digest(plain(typed), plain(settings().site_password))


def _sign(expires: str) -> str:
    key = f"{settings().session_secret}:{settings().site_password}"  # a new password signs everyone out
    return hmac.new(key.encode(), f"session:{expires}".encode(), "sha256").hexdigest()


def new_session() -> str:
    expires = str(int(time.time()) + SIGNED_IN_FOR)
    return f"{expires}.{_sign(expires)}"


def signed_in(request: Request) -> bool:
    expires, _, signature = request.cookies.get(COOKIE, "").partition(".")
    if not settings().is_public or not expires.isascii() or not expires.isdigit():
        return False
    return hmac.compare_digest(signature.encode(), _sign(expires).encode()) and int(expires) > time.time()


def safe_next(path: str) -> str:
    """Only pages of this site. An address that starts with two slashes leads elsewhere."""
    return path if re.fullmatch(r"/(?![/\\])[^\x00-\x20\\]*", path) and not path.startswith("/login") else "/jobs"


def turn_away(request: Request) -> Response | None:
    """None if the request may go on."""
    path = request.url.path
    if not path.startswith("/static/") and not requests.allow(visitor_ip(request)):
        return PlainTextResponse("That's a lot of pages in one minute. Please wait a moment.", 429, {"Retry-After": "60"})
    if path.startswith("/static/") or path in WITHOUT_LOGIN:
        return None
    if not signed_in(request):
        if "hx-request" in request.headers:  # a page that was left open until the session ended
            return Response(status_code=401, headers={"HX-Redirect": "/login"})
        here = path + (f"?{request.url.query}" if request.url.query else "")
        return RedirectResponse("/login" if here in ("/", "/jobs") else f"/login?next={quote(here)}", 303)
    return PlainTextResponse("Not found", 404) if path in OWNER_ONLY else None
