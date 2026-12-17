"""People sign in with Telegram. This asks Telegram who they are and remembers them.

It is Telegram's OpenID Connect flow (https://core.telegram.org/widgets/login): the visitor confirms on Telegram's page and
comes back with a code, and the website exchanges that code for their details directly with Telegram.
"""

import base64
import hashlib
import json
import secrets
import time
from dataclasses import dataclass
from urllib.parse import urlencode

import httpx
from psycopg import AsyncConnection

from app.core.config import settings

ISSUER = "https://oauth.telegram.org"
CALLBACK = "/login/telegram/callback"
SCOPE = "openid profile telegram:bot_access"  # bot_access: the bot may message them, for job alerts
SIGNED_IN_DAYS = 90


class TelegramError(Exception):
    pass


@dataclass(frozen=True)
class Person:
    telegram_id: int
    name: str
    username: str | None


def redirect_uri() -> str:
    return f"https://{settings().site_host}{CALLBACK}"


def authorization_url(state: str, verifier: str) -> str:
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    return f"{ISSUER}/auth?" + urlencode({
        "client_id": settings().telegram_client_id, "redirect_uri": redirect_uri(), "response_type": "code", "scope": SCOPE,
        "state": state, "code_challenge": challenge, "code_challenge_method": "S256",
    })  # fmt: skip


def read_id_token(token: str) -> Person:
    """Only for a token that came straight from Telegram over HTTPS. That connection proves where it's from, so the
    signature isn't checked (OpenID Connect Core 3.1.3.7). Never use this for a token that a browser sent."""
    try:
        payload = token.split(".")[1]
        claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
        audience = claims["aud"] if isinstance(claims["aud"], list) else [claims["aud"]]
        if claims["iss"] != ISSUER or settings().telegram_client_id not in map(str, audience):
            raise TelegramError("the token is for another site")
        if int(claims["exp"]) < time.time() - 60:
            raise TelegramError("the token has expired")
        telegram_id = int(claims["id"])
        username = " ".join(str(claims.get("preferred_username") or "").split())[:64] or None
        name = " ".join(str(claims.get("name") or "").replace("\x00", "").split())[:100] or username or "Friend"
    except (IndexError, KeyError, TypeError, ValueError) as exc:
        raise TelegramError(f"unexpected token: {type(exc).__name__}") from exc
    return Person(telegram_id, name, username)


class Telegram:
    def __init__(self, transport: httpx.AsyncBaseTransport | None = None):
        self._http = httpx.AsyncClient(base_url=ISSUER, timeout=15, transport=transport)

    async def aclose(self) -> None:
        await self._http.aclose()

    async def who(self, code: str, verifier: str) -> Person:
        s = settings()
        form = {"grant_type": "authorization_code", "code": code, "redirect_uri": redirect_uri(),
                "client_id": s.telegram_client_id, "code_verifier": verifier}  # fmt: skip
        try:
            r = await self._http.post("/token", data=form, auth=(s.telegram_client_id, s.telegram_client_secret))
            answer = r.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise TelegramError(type(exc).__name__) from exc
        # Telegram reports mistakes with status 200, so the answer itself has to be read.
        if not isinstance(answer, dict) or not isinstance(answer.get("id_token"), str):
            error = answer.get("error") if isinstance(answer, dict) else None
            raise TelegramError(f"no token (status {r.status_code}, {str(error)[:100]})")
        return read_id_token(answer["id_token"])


def _hash(token: str) -> bytes:
    return hashlib.sha256(token.encode()).digest()


async def sign_in(conn: AsyncConnection, person: Person) -> str:
    """Creates the account at the first visit. Returns the value for the cookie, which is stored only as a hash."""
    user = await (await conn.execute(
        """INSERT INTO app_user (telegram_id, name, username) VALUES (%s, %s, %s) ON CONFLICT (telegram_id)
           DO UPDATE SET name = EXCLUDED.name, username = EXCLUDED.username, last_login_at = now() RETURNING id""",
        (person.telegram_id, person.name, person.username),
    )).fetchone()  # fmt: skip
    token = secrets.token_urlsafe(32)
    await conn.execute(
        "INSERT INTO user_session (token_hash, user_id, expires_at) VALUES (%s, %s, now() + make_interval(days => %s))",
        (_hash(token), user["id"], SIGNED_IN_DAYS),
    )
    return token


async def find(conn: AsyncConnection, token: str) -> dict | None:
    return await (await conn.execute(
        """SELECT u.id, u.name, u.username, u.telegram_id, u.created_at, u.unreachable_at
           FROM user_session s JOIN app_user u ON u.id = s.user_id
           WHERE s.token_hash = %s AND s.expires_at > now()""", (_hash(token),)
    )).fetchone()  # fmt: skip


async def sign_out(conn: AsyncConnection, token: str) -> None:
    await conn.execute("DELETE FROM user_session WHERE token_hash = %s", (_hash(token),))


async def delete(conn: AsyncConnection, user_id: int) -> None:
    """Everything that belongs to the account goes with it (ON DELETE CASCADE)."""
    await conn.execute("DELETE FROM app_user WHERE id = %s", (user_id,))


async def delete_expired_sessions(conn: AsyncConnection) -> None:
    await conn.execute("DELETE FROM user_session WHERE expires_at < now()")
