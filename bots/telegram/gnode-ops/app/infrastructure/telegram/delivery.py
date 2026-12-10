"""Telegram as an *optional delivery channel* for backup files (never the only copy; never deletes anything).

Success means Telegram answered `ok: true` AND reported the same `file_size` as the local file. Anything else raises:
  429 -> RateLimited (retry later)      network/5xx -> DeliveryError (retryable)
  400/403/413 -> DeliveryRejected (retrying cannot help: bad chat id, bot blocked, file too large)

Per-chat idempotency (audit rc1): when one of several chats fails, the chats that already received the file must
not receive it again on retry/redelivery. Delivered chats are remembered in-process keyed by (key, sha256), the
partial refs travel on the raised `PartialDeliveryError.delivered`, and the engine persists them and passes them
back as `already_delivered` after a restart. API bodies are parsed defensively: a null/list/non-dict body or
`parameters` must become a DeliveryError, never an AttributeError that wedges delivery forever.
"""

from __future__ import annotations

import json
from collections import OrderedDict
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import aiohttp

from app.core.exceptions import DeliveryError, DeliveryRejected, RateLimited
from app.core.redaction import redact
from app.infrastructure.storage.base import DeliveryReceipt

_MAX_BODY = 1024 * 1024
_MAX_REMEMBERED = 512


class PartialDeliveryError(DeliveryError):
    """Some recipients got the file, others did not. `delivered` maps chat_id -> remote ref."""

    def __init__(self, message: str, delivered: dict[int, str]) -> None:
        super().__init__(message)
        self.delivered = delivered


class PartialDeliveryRejected(DeliveryRejected):
    """Partial delivery where every failure is permanent (retrying cannot help)."""

    def __init__(self, message: str, delivered: dict[int, str]) -> None:
        super().__init__(message)
        self.delivered = delivered


def parse_telegram_body(raw: bytes) -> dict[str, Any]:
    """Telegram JSON body -> dict, whatever actually arrived (null, list, HTML error page, ...)."""
    try:
        body = json.loads(raw.decode("utf-8", errors="replace")) if raw else {}
    except ValueError:
        return {}
    return body if isinstance(body, dict) else {}


def body_description(body: Mapping[str, Any]) -> str:
    desc = body.get("description")
    return redact(desc if isinstance(desc, str) else "")[:200]


def body_retry_after(body: Mapping[str, Any], default: float = 30.0) -> float:
    """retry_after from a 429 body, clamped to [1, 86400]; garbage becomes the default."""
    params = body.get("parameters")
    raw = params.get("retry_after") if isinstance(params, Mapping) else None
    if isinstance(raw, bool) or not isinstance(raw, (int, float, str)):
        value = default
    else:
        try:
            value = float(raw)
        except ValueError:
            value = default
    return min(max(value, 1.0), 86400.0)


def body_result(body: Mapping[str, Any]) -> dict[str, Any]:
    result = body.get("result")
    return result if isinstance(result, dict) else {}


class TelegramDocumentChannel:
    name = "telegram"

    def __init__(self, token: str, chat_ids: list[int], max_bytes: int, api_base: str = "https://api.telegram.org",
                 timeout_seconds: float = 600.0) -> None:
        self._token = token
        self.chat_ids = list(dict.fromkeys(int(c) for c in chat_ids))   # dedupe: never send twice to one chat
        self.max_bytes = max_bytes
        self.api_base = api_base.rstrip("/")
        self.timeout_seconds = timeout_seconds
        self.timeout = aiohttp.ClientTimeout(total=timeout_seconds, connect=15, sock_read=120)
        # (key, sha256) -> {chat_id: ref}; bounded, oldest evicted.
        self._delivered: OrderedDict[tuple[str, str], dict[int, str]] = OrderedDict()

    def accepts(self, size: int) -> str | None:
        if size > self.max_bytes:
            return f"file is {size / 2**20:.1f} MiB; Telegram bot uploads are limited to {self.max_bytes / 2**20:.0f} MiB"
        if not self.chat_ids:
            return "no Telegram chat configured"
        return None

    def _remember(self, key: str, sha256: str, delivered: dict[int, str]) -> None:
        slot = self._delivered.setdefault((key, sha256), {})
        slot.update(delivered)
        self._delivered.move_to_end((key, sha256))
        while len(self._delivered) > _MAX_REMEMBERED:
            self._delivered.popitem(last=False)

    async def deliver(self, path: Path, *, key: str, sha256: str, size: int, caption: str,
                      already_delivered: Mapping[int, str] | None = None) -> DeliveryReceipt:
        if not self.chat_ids:
            raise DeliveryRejected("no Telegram chat configured")
        delivered: dict[int, str] = dict(self._delivered.get((key, sha256), {}))
        if already_delivered:
            delivered.update({int(c): str(r) for c, r in already_delivered.items()})
        delivered = {c: r for c, r in delivered.items() if c in self.chat_ids}
        self._remember(key, sha256, delivered)
        todo = [c for c in self.chat_ids if c not in delivered]
        failures: list[str] = []
        failure_kinds: list[type[Exception]] = []
        if todo:
            async with aiohttp.ClientSession(timeout=self.timeout) as session:
                for chat_id in todo:
                    try:
                        delivered[chat_id] = await self._send_one(session, chat_id, path, size, caption)
                        self._remember(key, sha256, {chat_id: delivered[chat_id]})
                    except (RateLimited, DeliveryRejected, DeliveryError) as e:
                        if len(self.chat_ids) == 1:
                            raise
                        failures.append(f"{chat_id}: {e}")
                        failure_kinds.append(type(e))
        if failures:
            message = "; ".join(failures)
            if all(issubclass(k, DeliveryRejected) for k in failure_kinds):
                raise PartialDeliveryRejected(message, dict(delivered))
            raise PartialDeliveryError(message, dict(delivered))
        refs = [delivered[c] for c in self.chat_ids]
        return DeliveryReceipt(",".join(refs), True, per_recipient=dict(delivered))

    async def _send_one(self, session: aiohttp.ClientSession, chat_id: int, path: Path, size: int, caption: str) -> str:
        url = f"{self.api_base}/bot{self._token}/sendDocument"
        with open(path, "rb") as fh:
            form = aiohttp.FormData()
            form.add_field("chat_id", str(chat_id))
            form.add_field("caption", caption[:1000])
            form.add_field("document", fh, filename=path.name, content_type="application/octet-stream")
            try:
                async with session.post(url, data=form) as resp:
                    status = resp.status
                    body = parse_telegram_body(await resp.content.read(_MAX_BODY))
            except (aiohttp.ClientError, TimeoutError, OSError, ValueError) as e:
                raise DeliveryError(redact(f"Telegram upload failed: {type(e).__name__}: {e}")) from e
        desc = body_description(body)
        if status == 429:
            raise RateLimited("Telegram rate limit", body_retry_after(body))
        if status in (400, 401, 403, 404, 413):
            raise DeliveryRejected(f"Telegram refused the file (HTTP {status}): {desc}")
        if status >= 500 or body.get("ok") is not True:
            raise DeliveryError(f"Telegram error (HTTP {status}): {desc}")
        result = body_result(body)
        doc = result.get("document")
        file_size = doc.get("file_size") if isinstance(doc, Mapping) else None
        if isinstance(file_size, bool) or file_size != size:
            raise DeliveryError(f"Telegram reported file_size={file_size} but the local file is {size} bytes")
        message_id = result.get("message_id")
        return f"{chat_id}:{message_id if isinstance(message_id, int) else ''}"
