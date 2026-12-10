from __future__ import annotations

from typing import Any

import pytest

from app.core.exceptions import DeliveryError, DeliveryRejected, RateLimited
from app.infrastructure.database.db import Database
from app.services.notification_manager.service import (
    COOLDOWN_SECONDS,
    NotificationManager,
    RateLimiter,
    fingerprint,
    render,
)
from tests.conftest import FakeClock

TOKEN_LIKE = "123456789:" + "S" * 35


class FakeSender:
    def __init__(self) -> None:
        self.sent: list[tuple[int, str]] = []
        self.script: list[Exception | None] = []

    async def send(self, user_id: int, text: str) -> int | None:
        if self.script:
            exc = self.script.pop(0)
            if exc:
                raise exc
        self.sent.append((user_id, text))
        return len(self.sent)


async def _nosleep(_: float) -> None:
    return None


def make(db: Database, clock: FakeClock, sender: FakeSender, users: list[int] | None = None) -> NotificationManager:
    ids = [1, 2] if users is None else users

    async def rec() -> list[int]:
        return ids

    return NotificationManager(db, sender, rec, clock, RateLimiter(0, 0, clock, _nosleep))


async def rows(db: Database, sql: str = "SELECT * FROM notifications ORDER BY id") -> list[dict[str, Any]]:
    return await db.fetchall(sql)


async def test_critical_is_sent_immediately_to_every_recipient(db: Database, clock: FakeClock) -> None:
    s = FakeSender()
    n = make(db, clock, s)
    await n.emit("backup", "x", "critical", "Backup failed", "boom")
    stats = await n.flush()
    assert stats["sent"] == 2 and {u for u, _ in s.sent} == {1, 2}
    assert (await rows(db))[0]["status"] == "sent"


async def test_duplicate_inside_cooldown_is_suppressed_and_counted(db: Database, clock: FakeClock) -> None:
    s = FakeSender()
    n = make(db, clock, s)
    assert await n.emit("disk", "/", "error", "Disk full") is not None
    clock.advance(11)
    await n.flush()
    for _ in range(5):
        clock.advance(60)
        assert await n.emit("disk", "/", "error", "Disk full") is None
    await n.flush()
    assert len(s.sent) == 2                       # one message x two recipients, not six
    assert (await rows(db))[0]["suppressed_count"] == 5


async def test_alert_repeats_after_cooldown(db: Database, clock: FakeClock) -> None:
    s = FakeSender()
    n = make(db, clock, s)
    await n.emit("disk", "/", "error", "Disk full")
    clock.advance(11)
    await n.flush()
    clock.advance(COOLDOWN_SECONDS["error"] + 1)
    assert await n.emit("disk", "/", "error", "Disk full") is not None


async def test_escalation_breaks_through_cooldown(db: Database, clock: FakeClock) -> None:
    n = make(db, clock, FakeSender())
    await n.emit("disk", "/", "warning", "Disk 85%")
    assert await n.emit("disk", "/", "critical", "Disk 99%") is not None


async def test_different_keys_are_not_deduplicated(db: Database, clock: FakeClock) -> None:
    n = make(db, clock, FakeSender())
    assert await n.emit("backup", "a", "error", "a failed") is not None
    assert await n.emit("backup", "b", "error", "b failed") is not None


async def test_burst_in_one_group_becomes_a_single_digest(db: Database, clock: FakeClock) -> None:
    s = FakeSender()
    n = make(db, clock, s, users=[1])
    for i in range(5):
        await n.emit("update", f"svc{i}", "info", f"svc{i} has an update", group="updates")
    clock.advance(200)
    await n.flush()
    assert len(s.sent) == 1
    assert "5 updates" in s.sent[0][1] and "svc4" in s.sent[0][1]
    statuses = [r["status"] for r in await rows(db)]
    assert statuses.count("sent") == 1 and statuses.count("suppressed") == 4


async def test_critical_is_never_grouped(db: Database, clock: FakeClock) -> None:
    s = FakeSender()
    n = make(db, clock, s, users=[1])
    await n.emit("a", "1", "critical", "one", group="g")
    await n.emit("a", "2", "critical", "two", group="g")
    await n.flush()
    assert len(s.sent) == 2


async def test_low_severity_waits_for_its_group_window(db: Database, clock: FakeClock) -> None:
    s = FakeSender()
    n = make(db, clock, s, users=[1])
    await n.emit("x", "1", "info", "later")
    await n.flush()
    assert s.sent == []
    clock.advance(121)
    await n.flush()
    assert len(s.sent) == 1


async def test_resolve_sends_one_recovery_and_only_after_an_alert(db: Database, clock: FakeClock) -> None:
    s = FakeSender()
    n = make(db, clock, s, users=[1])
    assert await n.resolve("disk", "/", "Disk OK") is None       # nothing was alerted: stay quiet
    await n.emit("disk", "/", "critical", "Disk full")
    await n.flush()
    assert await n.resolve("disk", "/", "Disk recovered") is not None
    clock.advance(130)
    await n.flush()
    assert len(s.sent) == 2 and "recovered" in s.sent[1][1]
    assert await n.resolve("disk", "/", "Disk recovered") is None  # only once


async def test_flapping_is_damped_then_realerts(db: Database, clock: FakeClock) -> None:
    n = make(db, clock, FakeSender(), users=[1])
    await n.emit("svc", "x", "error", "down")
    clock.advance(11)
    await n.flush()
    await n.resolve("svc", "x", "up")
    clock.advance(30)
    assert await n.emit("svc", "x", "error", "down") is None     # inside the flap window
    clock.advance(400)
    assert await n.emit("svc", "x", "error", "down") is not None


async def test_transient_failure_is_retried_with_backoff(db: Database, clock: FakeClock) -> None:
    s = FakeSender()
    s.script = [DeliveryError("net"), DeliveryError("net")]
    n = make(db, clock, s, users=[1])
    await n.emit("a", "1", "critical", "t")
    assert (await n.flush())["retry"] == 1
    assert (await n.flush())["sent"] == 0                         # not due yet
    clock.advance(31)
    assert (await n.flush())["retry"] == 1
    clock.advance(61)
    assert (await n.flush())["sent"] == 1
    d = (await rows(db, "SELECT * FROM notification_deliveries"))[0]
    assert d["status"] == "sent" and d["attempts"] == 3 and d["message_id"] == 1
    assert (await rows(db))[0]["status"] == "sent"


async def test_rejected_recipient_fails_without_blocking_others(db: Database, clock: FakeClock) -> None:
    s = FakeSender()
    s.script = [DeliveryRejected("bot was blocked by the user")]
    n = make(db, clock, s)
    await n.emit("a", "1", "critical", "t")
    stats = await n.flush()
    assert stats == {"sent": 1, "retry": 0, "failed": 1}
    ds = await rows(db, "SELECT user_id, status, last_error FROM notification_deliveries ORDER BY user_id")
    assert [d["status"] for d in ds] == ["failed", "sent"] and "blocked" in ds[0]["last_error"]
    assert (await rows(db))[0]["status"] == "sent"                # at least one user was reached


async def test_rate_limited_honours_retry_after_without_burning_an_attempt(db: Database, clock: FakeClock) -> None:
    s = FakeSender()
    s.script = [RateLimited("slow down", 45)]
    n = make(db, clock, s, users=[1])
    await n.emit("a", "1", "critical", "t")
    await n.flush()
    d = (await rows(db, "SELECT * FROM notification_deliveries"))[0]
    assert d["attempts"] == 0 and d["next_attempt_at"] == pytest.approx(clock() + 45)
    clock.advance(46)
    assert (await n.flush())["sent"] == 1


async def test_gives_up_after_max_attempts(db: Database, clock: FakeClock) -> None:
    s = FakeSender()
    s.script = [DeliveryError("down")] * 10
    n = make(db, clock, s, users=[1])
    await n.emit("a", "1", "critical", "t")
    for _ in range(8):
        await n.flush()
        clock.advance(4000)
    assert (await rows(db))[0]["status"] == "failed"
    assert (await rows(db, "SELECT attempts FROM notification_deliveries"))[0]["attempts"] == 6


async def test_no_recipients_is_recorded_as_failed_not_lost(db: Database, clock: FakeClock) -> None:
    n = make(db, clock, FakeSender(), users=[])
    await n.emit("a", "1", "critical", "t")
    await n.flush()
    assert (await rows(db))[0]["status"] == "failed"


async def test_secrets_never_reach_the_message_or_the_table(db: Database, clock: FakeClock) -> None:
    s = FakeSender()
    n = make(db, clock, s, users=[1])
    await n.emit("a", "1", "critical", f"token {TOKEN_LIKE}", "password=hunter2hunter2 url https://u:pw12345@h/x")
    await n.flush()
    blob = s.sent[0][1] + str(await rows(db))
    for secret in (TOKEN_LIKE, "hunter2hunter2", "pw12345"):
        assert secret not in blob


def test_messages_are_html_escaped() -> None:
    out = render("error", "<script>x</script>", "a & b <i>")
    assert "<script>" not in out and "&lt;script&gt;" in out and "&amp;" in out


async def test_rate_limiter_spaces_sends_per_chat() -> None:
    t = [0.0]
    slept: list[float] = []

    async def sleep(d: float) -> None:
        slept.append(d)
        t[0] += d

    rl = RateLimiter(0.0, 1.0, lambda: t[0], sleep)
    await rl.acquire(5)
    await rl.acquire(5)
    await rl.acquire(6)
    assert slept == [pytest.approx(1.0)]


async def test_purge_only_removes_old_terminal_rows(db: Database, clock: FakeClock) -> None:
    n = make(db, clock, FakeSender(), users=[1])
    await n.emit("a", "old", "critical", "old")
    await n.flush()
    clock.advance(40 * 86400)
    await n.emit("a", "pending", "critical", "new")
    assert await n.purge(30) == 1
    assert len(await rows(db)) == 1


def test_fingerprint_is_stable_and_separates_fields() -> None:
    assert fingerprint("a", "bc") != fingerprint("ab", "c")
    assert fingerprint("a", "b") == fingerprint("a", "b")
