from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from app.core.exceptions import DeliveryError, DeliveryRejected, RateLimited
from app.infrastructure.storage.local import MountedDirChannel
from app.infrastructure.telegram.delivery import TelegramDocumentChannel

TOKEN = "123456789:" + "T" * 35


class Fake:
    def __init__(self) -> None:
        self.requests: list[dict[str, Any]] = []
        self.responder: Callable[[int, int], tuple[int, dict[str, Any]]] = lambda chat, size: (200, {"ok": True, "result": {"message_id": 7, "document": {"file_size": size}}})

    async def handler(self, request: web.Request) -> web.Response:
        reader = await request.multipart()
        fields: dict[str, Any] = {"path": request.path}
        size = 0
        async for part in reader:
            if part.name == "document":
                size = len(await part.read())
                fields["filename"] = part.filename
            else:
                fields[part.name or "?"] = (await part.text())
        fields["size"] = size
        self.requests.append(fields)
        status, body = self.responder(int(fields["chat_id"]), size)
        return web.json_response(body, status=status)


@pytest.fixture
async def server() -> AsyncIterator[tuple[Fake, str]]:
    fake = Fake()
    app = web.Application()
    app.router.add_post("/bot{token}/sendDocument", fake.handler)
    srv = TestServer(app)
    await srv.start_server()
    yield fake, str(srv.make_url("")).rstrip("/")
    await srv.close()


@pytest.fixture
def blob(tmp_path: Path) -> Path:
    p = tmp_path / "a.sql.gz"
    p.write_bytes(b"x" * 5000)
    return p


def chan(base: str, chats: list[int] | None = None, max_bytes: int = 10**6) -> TelegramDocumentChannel:
    return TelegramDocumentChannel(TOKEN, chats or [42], max_bytes, api_base=base, timeout_seconds=5)


async def test_success_verified_by_reported_size(server: tuple[Fake, str], blob: Path) -> None:
    fake, base = server
    rec = await chan(base).deliver(blob, key="k", sha256="s", size=5000, caption="hello")
    assert rec.verified and rec.remote_ref == "42:7"
    assert fake.requests[0]["chat_id"] == "42" and fake.requests[0]["size"] == 5000 and fake.requests[0]["filename"] == "a.sql.gz"


async def test_size_mismatch_in_response_is_not_success(server: tuple[Fake, str], blob: Path) -> None:
    fake, base = server
    fake.responder = lambda c, s: (200, {"ok": True, "result": {"message_id": 1, "document": {"file_size": s - 1}}})
    with pytest.raises(DeliveryError, match="file_size"):
        await chan(base).deliver(blob, key="k", sha256="s", size=5000, caption="")


async def test_ok_false_and_server_errors_are_retryable_errors(server: tuple[Fake, str], blob: Path) -> None:
    fake, base = server
    fake.responder = lambda c, s: (200, {"ok": False, "description": "weird"})
    with pytest.raises(DeliveryError) as e1:
        await chan(base).deliver(blob, key="k", sha256="s", size=5000, caption="")
    assert e1.value.retryable
    fake.responder = lambda c, s: (502, {"ok": False, "description": "bad gateway"})
    with pytest.raises(DeliveryError) as e2:
        await chan(base).deliver(blob, key="k", sha256="s", size=5000, caption="")
    assert e2.value.retryable


@pytest.mark.parametrize("status", [400, 403, 413])
async def test_client_errors_are_permanent_rejections(server: tuple[Fake, str], blob: Path, status: int) -> None:
    fake, base = server
    fake.responder = lambda c, s: (status, {"ok": False, "description": "Bad Request: chat not found"})
    with pytest.raises(DeliveryRejected) as e:
        await chan(base).deliver(blob, key="k", sha256="s", size=5000, caption="")
    assert not e.value.retryable


async def test_rate_limit_carries_retry_after(server: tuple[Fake, str], blob: Path) -> None:
    fake, base = server
    fake.responder = lambda c, s: (429, {"ok": False, "parameters": {"retry_after": 17}})
    with pytest.raises(RateLimited) as e:
        await chan(base).deliver(blob, key="k", sha256="s", size=5000, caption="")
    assert e.value.retry_after == 17 and e.value.retryable


async def test_network_failure_is_retryable_and_never_leaks_the_token(blob: Path) -> None:
    with pytest.raises(DeliveryError) as e:
        await chan("http://127.0.0.1:9").deliver(blob, key="k", sha256="s", size=5000, caption="")   # nothing listens on port 9
    assert e.value.retryable and TOKEN not in str(e.value) and "T" * 20 not in str(e.value)


async def test_multiple_chats_all_must_succeed(server: tuple[Fake, str], blob: Path) -> None:
    fake, base = server
    fake.responder = lambda c, s: (200, {"ok": True, "result": {"message_id": c, "document": {"file_size": s}}}) if c == 1 else (403, {"ok": False, "description": "blocked"})
    with pytest.raises(DeliveryError, match="2:"):
        await chan(base, [1, 2]).deliver(blob, key="k", sha256="s", size=5000, caption="")


def test_size_limit_and_chat_required(tmp_path: Path) -> None:
    c = chan("http://x", max_bytes=1000)
    assert "limited" in (c.accepts(2000) or "") and c.accepts(500) is None
    assert "no Telegram chat" in (TelegramDocumentChannel(TOKEN, [], 10**6).accepts(10) or "")


async def test_mounted_dir_channel_copies_atomically_and_verifies(tmp_path: Path, blob: Path) -> None:
    import hashlib
    dest = tmp_path / "nas"
    dest.mkdir()
    ch = MountedDirChannel("nas", dest)
    sha = hashlib.sha256(blob.read_bytes()).hexdigest()
    rec = await ch.deliver(blob, key="db1/a.sql.gz", sha256=sha, size=5000, caption="")
    assert rec.verified and (dest / "db1" / "a.sql.gz").read_bytes() == blob.read_bytes() and blob.exists()
    with pytest.raises(DeliveryError):
        await ch.deliver(blob, key="db1/b.sql.gz", sha256="0" * 64, size=5000, caption="")     # checksum mismatch after copy
    assert not list(dest.rglob("b.sql.gz*")), "no partial/bad copy left behind"
    with pytest.raises(DeliveryError, match="escapes"):
        await ch.deliver(blob, key="../evil", sha256=sha, size=5000, caption="")
