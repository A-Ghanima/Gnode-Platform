"""Plain-text Telegram `sendMessage` used by the notification engine. Maps HTTP outcomes to the same error taxonomy as the
document channel: 429 -> RateLimited(retry_after), 400/401/403/404 -> DeliveryRejected (e.g. the user blocked the bot),
5xx/network -> DeliveryError (retryable).

Truncation is HTML-safe (audit rc1): cutting raw HTML at 4000 chars split tags/entities and Telegram answered
400, losing the message. `clip_html` never splits a tag or entity and closes every tag it leaves open.
"""

from __future__ import annotations

import re

import aiohttp

from app.core.exceptions import DeliveryError, DeliveryRejected, RateLimited
from app.core.redaction import redact
from app.infrastructure.telegram.delivery import body_description, body_result, body_retry_after, parse_telegram_body

_TAG = re.compile(r"<(/?)([A-Za-z][A-Za-z0-9-]*)(?:\s[^<>]*)?>")
_ENTITY = re.compile(r"&(?:#[0-9]+|#x[0-9A-Fa-f]+|[A-Za-z][A-Za-z0-9]+);")
_VOID = frozenset({"br", "hr", "img", "input"})


def clip_html(text: str, limit: int = 4000) -> str:
    """Truncate Telegram HTML to `limit` chars without splitting a tag/entity; open tags are closed."""
    if limit <= 0:
        return ""
    if len(text) <= limit:
        return text
    out: list[str] = []
    open_tags: list[str] = []
    used = 0
    i = 0
    while i < len(text):
        tag = _TAG.match(text, i)
        entity = None if tag else _ENTITY.match(text, i)
        if tag:
            token, closing, name = tag.group(0), bool(tag.group(1)), tag.group(2).lower()
            if closing:
                # Reserve room for the closing tags that remain open after this one.
                stack = open_tags[:-1] if open_tags and open_tags[-1] == name else open_tags
                reserve = sum(len(t) + 3 for t in stack)
                if used + len(token) + reserve > limit:
                    break
                if open_tags and open_tags[-1] == name:
                    open_tags.pop()
            else:
                reserve = sum(len(t) + 3 for t in open_tags) + (0 if name in _VOID else len(name) + 3)
                if used + len(token) + reserve > limit:
                    break
                if name not in _VOID:
                    open_tags.append(name)
            out.append(token)
            used += len(token)
            i = tag.end()
            continue
        token = entity.group(0) if entity else text[i]
        reserve = sum(len(t) + 3 for t in open_tags)
        if used + len(token) + reserve > limit:
            break
        out.append(token)
        used += len(token)
        i += len(token)
    out.extend(f"</{name}>" for name in reversed(open_tags))
    return "".join(out)


class TelegramMessageSender:
    def __init__(self, token: str, api_base: str = "https://api.telegram.org", timeout_seconds: float = 30.0) -> None:
        self._token = token
        self.api_base = api_base.rstrip("/")
        self._timeout = aiohttp.ClientTimeout(total=timeout_seconds, connect=10)
        self._session: aiohttp.ClientSession | None = None

    async def close(self) -> None:
        if self._session is not None:
            await self._session.close()
            self._session = None

    async def send(self, user_id: int, text: str) -> int | None:
        if not text:
            raise DeliveryRejected("refusing to send an empty Telegram message")
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(timeout=self._timeout)
        payload = {"chat_id": user_id, "text": clip_html(text, 4000), "parse_mode": "HTML",
                   "disable_web_page_preview": True}
        try:
            async with self._session.post(f"{self.api_base}/bot{self._token}/sendMessage", json=payload) as resp:
                status = resp.status
                body = parse_telegram_body(await resp.content.read(1024 * 1024))
        except (aiohttp.ClientError, TimeoutError, OSError, ValueError) as e:
            raise DeliveryError(redact(f"Telegram send failed: {type(e).__name__}: {e}")) from e
        desc = body_description(body)
        if status == 429:
            raise RateLimited("Telegram rate limit", body_retry_after(body))
        if status in (400, 401, 403, 404):
            raise DeliveryRejected(f"Telegram refused the message (HTTP {status}): {desc}")
        if status >= 500 or body.get("ok") is not True:
            raise DeliveryError(f"Telegram error (HTTP {status}): {desc}")
        mid = body_result(body).get("message_id")
        return int(mid) if isinstance(mid, int) and not isinstance(mid, bool) else None
