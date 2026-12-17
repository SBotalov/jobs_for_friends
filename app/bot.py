"""The Telegram bot. It writes only to people who turned on an alert, and answers when someone writes to it."""

import logging
import time
from collections.abc import AsyncIterator
from typing import Any

import httpx

log = logging.getLogger(__name__)
LISTEN = 10  # seconds that one request waits for news; the worker can't stop in between


class BotError(Exception):
    def __init__(self, reason: str, refused: bool = False):
        super().__init__(reason)
        self.refused = refused  # Telegram understood the request and said no, so sending it again won't help


class Unreachable(BotError):
    """The person blocked the bot, never allowed it to write, or has no account any more."""


class Bot:
    def __init__(self, token: str, transport: httpx.AsyncBaseTransport | None = None):
        # The address contains the token. Never log it, or an error that names it.
        self._http = httpx.AsyncClient(base_url=f"https://api.telegram.org/bot{token}/", timeout=LISTEN + 15, transport=transport)
        self._quiet_until = 0.0
        self._listen_again = 0.0
        self._next_update = 0
        self._name = ""

    async def aclose(self) -> None:
        await self._http.aclose()

    async def call(self, method: str, **params: Any) -> Any:
        if time.monotonic() < self._quiet_until:
            raise BotError("Telegram asked for a break")
        try:
            answer = (await self._http.post(method, json=params)).json()
        except (httpx.HTTPError, ValueError) as exc:
            raise BotError(type(exc).__name__) from None
        if not isinstance(answer, dict):
            raise BotError("unexpected answer")
        if answer.get("ok"):
            return answer.get("result")
        code, reason = answer.get("error_code"), str(answer.get("description"))[:200]
        if code == 429:
            self._quiet_until = time.monotonic() + int((answer.get("parameters") or {}).get("retry_after", 60))
        if method == "sendMessage" and (code == 403 or "chat not found" in reason.lower()):
            raise Unreachable(reason, refused=True)
        raise BotError(f"{code} {reason}", refused=code in (400, 403))

    async def name(self) -> str:
        """Its username, for links to it. Empty if Telegram doesn't answer."""
        if not self._name:
            try:
                self._name = (await self.call("getMe"))["username"]
            except BotError as exc:
                log.warning("the bot's name is unknown: %s", exc)
        return self._name

    async def send(self, telegram_id: int, html: str, buttons: list[list[dict[str, str]]] | None = None) -> None:
        keyboard = {"reply_markup": {"inline_keyboard": buttons}} if buttons else {}
        await self.call("sendMessage", chat_id=telegram_id, text=html, parse_mode="HTML",
                        link_preview_options={"is_disabled": True}, **keyboard)  # fmt: skip

    async def updates(self) -> AsyncIterator[dict[str, Any]]:
        """What people wrote or pressed since the last time. Waits a moment for it."""
        if time.monotonic() < self._listen_again:
            return
        try:
            news = await self.call("getUpdates", offset=self._next_update, timeout=LISTEN,
                                   allowed_updates=["message", "callback_query"])  # fmt: skip
        except BotError:
            self._listen_again = time.monotonic() + 60
            raise
        for update in news:
            self._next_update = update["update_id"] + 1  # first, so that one we can't handle doesn't come back forever
            yield update
