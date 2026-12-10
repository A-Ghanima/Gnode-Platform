"""Delivery channels: places a finished, verified backup artifact is *copied to*.

A channel never deletes anything and never decides retention. Whether a copy "worked" is judged from the
destination's own answer (`DeliveryReceipt.verified`), not from the absence of an exception.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol


@dataclass(frozen=True)
class DeliveryReceipt:
    remote_ref: str
    verified: bool        # the destination confirmed size/checksum (not just "request returned 200")
    # Per-recipient refs when a channel fans out (e.g. Telegram chats: {chat_id: "chat:message"}).
    # The engine persists these so a redelivery sweep can skip recipients who already have the file.
    per_recipient: Mapping[int, str] = field(default_factory=dict)


class DeliveryChannel(Protocol):
    name: str

    def accepts(self, size: int) -> str | None:
        """None if the file may be sent, otherwise a human reason (e.g. too large)."""

    async def deliver(self, path: Path, *, key: str, sha256: str, size: int, caption: str) -> DeliveryReceipt: ...
