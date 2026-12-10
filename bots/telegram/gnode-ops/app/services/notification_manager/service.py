"""The single notification engine. Every module raises events through `emit()` / `resolve()`; nothing else talks to users.

Behaviour (each point has a test):
  dedup       same fingerprint (category + key) inside the severity cooldown -> not sent again, counter incremented.
              Failed and group-merged (suppressed) rows dedup too, with a shorter backoff for failed rows, so a
              condition that could not be delivered is not re-emitted on every sample
  recovery    resolve() cancels still-pending alerts (they are never delivered after recovery), resolves sent /
              merged / failed ones, and sends one "recovered" message only if an alert actually reached someone;
              the flap window runs from `resolved_at`, not from creation
  priority    critical is sent immediately and never grouped; lower severities wait a short window so bursts merge
  grouping    pending notifications sharing a group_key are merged into one digest message; merged members keep
              `merged_into` pointing at the digest lead so their dedup/resolve follow the digest's fate
  delivery    one row per (notification, recipient) with attempts, next_attempt_at, last_error, message_id;
              recipients are re-checked against the users table at attempt time (removed/blocked/demoted/
              notifications-off users are skipped) when the default recipient source is in use
  retry       transient errors back off exponentially; RateLimited honours retry_after without burning a normal
              attempt, but every attempt (including 429s) counts toward MAX_TOTAL_ATTEMPTS; rejected (blocked
              bot) fails at once
  rate limit  global and per-chat spacing so a burst cannot trip Telegram's flood control
  retention   purge() removes old terminal rows
Messages are redacted and HTML-escaped, and truncation is done on the plain text with the escaped length
budgeted, so a cut can never split an entity or leave a tag unclosed. Nothing here deletes data other than `purge()`.
"""

from __future__ import annotations

import asyncio
import hashlib
import html
import logging
import sqlite3
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Protocol

from app.core.exceptions import DeliveryRejected, RateLimited, classify
from app.core.redaction import ev, redact, safe_exc
from app.infrastructure.database.db import Database, Row

log = logging.getLogger("notify")

SEVERITIES = ("info", "warning", "error", "critical")
_ICON = {"info": "ℹ️", "warning": "⚠️", "error": "❌", "critical": "🚨"}
COOLDOWN_SECONDS = {"info": 24 * 3600, "warning": 6 * 3600, "error": 3600, "critical": 900}
GROUP_WINDOW_SECONDS = {"info": 120, "warning": 60, "error": 10, "critical": 0}
FLAP_WINDOW_SECONDS = 300
FAILED_BACKOFF_SECONDS = 3600     # re-emit a failed alert at most hourly (or the severity cooldown, if shorter)
MAX_ATTEMPTS = 6                  # non-rate-limit attempts
MAX_TOTAL_ATTEMPTS = MAX_ATTEMPTS + 10   # including HTTP 429s: rate limiting cannot retry forever
MAX_MESSAGE = 3800


class Sender(Protocol):
    async def send(self, user_id: int, text: str) -> int | None: ...


RecipientsFn = Callable[[], Awaitable[list[int]]]


@dataclass(frozen=True)
class ResolveResult:
    """What resolve() actually did. `recovery_id` is the queued recovery notification, if any."""

    recovery_id: int | None
    cancelled_pending: int = 0     # alerts cancelled before (full) delivery: no recovery message for these
    resolved_sent: int = 0         # alerts that had reached at least one recipient
    resolved_other: int = 0        # failed / merged-into-unsent-digest alerts quietly closed


async def default_recipients(db: Database) -> list[int]:
    """Active admins and super admins who have not switched notifications off."""
    rows = await db.fetchall(
        "SELECT u.telegram_id AS id FROM users u JOIN roles r ON r.name = u.role "
        "WHERE u.status = 'active' AND r.rank >= (SELECT rank FROM roles WHERE name = 'admin') "
        "AND NOT EXISTS (SELECT 1 FROM user_settings s WHERE s.user_id = u.telegram_id AND s.key = 'notify' AND s.value = 'off') "
        "ORDER BY u.telegram_id"
    )
    return [int(r["id"]) for r in rows]


def fingerprint(category: str, key: str) -> str:
    return hashlib.sha256(f"{category}\x1f{key}".encode()).hexdigest()[:32]


class RateLimiter:
    """Minimum spacing between sends: globally and per chat."""

    def __init__(self, global_interval: float = 0.05, per_chat_interval: float = 1.0,
                 clock: Callable[[], float] = time.monotonic,
                 sleep: Callable[[float], Awaitable[None]] = asyncio.sleep) -> None:
        self.global_interval = global_interval
        self.per_chat_interval = per_chat_interval
        self._clock = clock
        self._sleep = sleep
        self._last_global = float("-inf")
        self._last_chat: dict[int, float] = {}

    async def acquire(self, chat_id: int) -> None:
        now = self._clock()
        wait = max(self._last_global + self.global_interval - now,
                   self._last_chat.get(chat_id, float("-inf")) + self.per_chat_interval - now, 0.0)
        if wait > 0:
            await self._sleep(wait)
        t = self._clock() if wait == 0 else now + wait
        self._last_global = t
        self._last_chat[chat_id] = t


def _escape_clip(text: str, budget: int) -> str:
    """HTML-escape `text`, truncating the PLAIN text so the escaped form fits `budget` chars.
    Never splits an entity (e.g. `&amp;`) and appends an ellipsis when truncated."""
    if budget <= 0:
        return ""
    escaped = html.escape(text)
    if len(escaped) <= budget:
        return escaped
    out: list[str] = []
    used = 0
    for ch in text:
        piece = html.escape(ch)
        if used + len(piece) > budget - 1:      # reserve 1 char for the ellipsis
            break
        out.append(piece)
        used += len(piece)
    return "".join(out) + "…"


def render(severity: str, title: str, body: str) -> str:
    icon = _ICON.get(severity, "")
    head = f"{icon} <b>" if icon else "<b>"
    tail = "</b>"
    title_budget = min(1000, MAX_MESSAGE - len(head) - len(tail))
    text = head + _escape_clip(redact(title), title_budget) + tail
    if body:
        remaining = MAX_MESSAGE - len(text) - 1
        if remaining > 0:
            text += "\n" + _escape_clip(redact(body), remaining)
    return text


class NotificationManager:
    def __init__(self, db: Database, sender: Sender, recipients: RecipientsFn | None = None,
                 clock: Callable[[], float] = time.time, limiter: RateLimiter | None = None,
                 validate_recipients: bool | None = None) -> None:
        """`validate_recipients`: re-check each recipient against the users table at attempt time.
        Defaults to True when the default (users-table) recipient source is used, False for a custom
        recipient function (whose ids may not be users at all, e.g. a group chat)."""
        self.db = db
        self.sender = sender
        self._recipients = recipients or (lambda: default_recipients(db))
        self.validate_recipients = (recipients is None) if validate_recipients is None else validate_recipients
        self.clock = clock
        self.limiter = limiter or RateLimiter()
        self._flush_lock = asyncio.Lock()

    # ------------------------------------------------------------------ producers
    async def emit(self, category: str, key: str, severity: str, title: str, body: str = "", group: str | None = None) -> int | None:
        """Queue a notification. Returns its id, or None if it was suppressed as a duplicate."""
        if severity not in SEVERITIES:
            raise ValueError(f"bad severity {severity!r}")
        fp = fingerprint(category, key)
        now = self.clock()
        title, body = redact(title)[:200], redact(body)[:3000]

        def fn(c: sqlite3.Connection) -> int | None:
            cooldown = COOLDOWN_SECONDS[severity]
            prev = c.execute(
                "SELECT n.id, n.status, n.severity, n.created_at, n.resolved_at, lead.status AS lead_status "
                "FROM notifications n LEFT JOIN notifications lead ON lead.id = n.merged_into "
                "WHERE n.fingerprint=? AND n.status IN ('pending','sent','resolved','failed','suppressed') "
                "ORDER BY n.id DESC LIMIT 1", (fp,)).fetchone()
            escalated = prev is not None and SEVERITIES.index(severity) > SEVERITIES.index(prev["severity"])
            if prev is not None and not escalated:
                status = prev["status"]
                if status == "resolved":
                    since = prev["resolved_at"] if prev["resolved_at"] is not None else prev["created_at"]
                    window = FLAP_WINDOW_SECONDS
                elif status == "failed" or (status == "suppressed" and prev["lead_status"] == "failed"):
                    since, window = prev["created_at"], min(cooldown, FAILED_BACKOFF_SECONDS)
                else:
                    # pending / sent / suppressed-into-a-live-digest: the alert is (being) delivered.
                    since, window = prev["created_at"], cooldown
                if now - since < window:
                    c.execute("UPDATE notifications SET suppressed_count = suppressed_count + 1 WHERE id=?", (prev["id"],))
                    return None
            due = now + GROUP_WINDOW_SECONDS[severity]
            cur = c.execute(
                "INSERT INTO notifications(fingerprint,category,severity,title,body,group_key,status,created_at,due_at) "
                "VALUES (?,?,?,?,?,?, 'pending', ?, ?)", (fp, category, severity, title, body, group, now, due))
            return int(cur.lastrowid or 0)

        return await self.db.tx(fn)

    async def resolve(self, category: str, key: str, title: str, body: str = "") -> int | None:
        """The condition cleared. Returns the recovery notification id, or None if no recovery message
        was queued (nothing alerted, or the alert was cancelled before delivery). See resolve_detailed()."""
        return (await self.resolve_detailed(category, key, title, body)).recovery_id

    async def resolve_detailed(self, category: str, key: str, title: str, body: str = "") -> ResolveResult:
        fp = fingerprint(category, key)
        now = self.clock()

        def fn(c: sqlite3.Connection) -> ResolveResult:
            rows = c.execute(
                "SELECT n.id, n.status, n.merged_into, lead.status AS lead_status, "
                "(SELECT COUNT(*) FROM notification_deliveries d WHERE d.notification_id = n.id AND d.status='sent') AS sent_n, "
                "(SELECT COUNT(*) FROM notification_deliveries d WHERE d.notification_id = lead.id AND d.status='sent') AS lead_sent_n "
                "FROM notifications n LEFT JOIN notifications lead ON lead.id = n.merged_into "
                "WHERE n.fingerprint=? AND n.status IN ('pending','sent','failed','suppressed')", (fp,)).fetchall()
            if not rows:
                return ResolveResult(None)
            cancelled = resolved_sent = resolved_other = 0
            reached_someone = False
            for r in rows:
                if r["status"] == "sent" or r["sent_n"] or (r["status"] == "suppressed" and (r["lead_status"] == "sent" or r["lead_sent_n"])):
                    resolved_sent += 1
                    reached_someone = True
                elif r["status"] == "pending":
                    cancelled += 1
                else:
                    resolved_other += 1
                c.execute("UPDATE notifications SET status='resolved', resolved_at=? WHERE id=?", (now, r["id"]))
                # Cancel undelivered copies: a pending alert must never arrive after its recovery.
                c.execute(
                    "UPDATE notification_deliveries SET status='failed', last_error='resolved before delivery' "
                    "WHERE notification_id=? AND status='pending'", (r["id"],))
            recovery_id = None
            if reached_someone:
                cur = c.execute(
                    "INSERT INTO notifications(fingerprint,category,severity,title,body,group_key,status,created_at,due_at) "
                    "VALUES (?,?, 'info', ?,?, NULL, 'pending', ?, ?)",
                    (f"recovered:{fp}", category, redact(title)[:200], redact(body)[:3000], now, now))
                recovery_id = int(cur.lastrowid or 0)
            return ResolveResult(recovery_id, cancelled, resolved_sent, resolved_other)

        return await self.db.tx(fn)

    # ------------------------------------------------------------------ delivery
    async def flush(self) -> dict[str, int]:
        """One delivery pass: merge groups, create delivery rows, send what is due. Safe to call repeatedly."""
        async with self._flush_lock:
            now = self.clock()
            await self.db.tx(lambda c: self._merge_groups(c, now))
            recipients = await self._recipients()
            await self.db.tx(lambda c: self._create_deliveries(c, now, recipients))
            stats = {"sent": 0, "retry": 0, "failed": 0}
            due = await self.db.fetchall(
                "SELECT d.id, d.notification_id, d.user_id, d.attempts, d.total_attempts, n.severity, n.title, n.body, n.status AS n_status "
                "FROM notification_deliveries d JOIN notifications n ON n.id = d.notification_id "
                "WHERE d.status='pending' AND d.next_attempt_at <= ? ORDER BY n.severity='critical' DESC, d.id LIMIT 100", (now,))
            for row in due:
                outcome = await self._attempt(row)
                stats[outcome] += 1
            await self.db.tx(lambda c: self._settle(c, self.clock()))
            return stats

    @staticmethod
    def _merge_groups(c: sqlite3.Connection, now: float) -> None:
        groups = c.execute(
            "SELECT group_key FROM notifications WHERE status='pending' AND group_key IS NOT NULL AND due_at <= ? "
            "AND severity != 'critical' GROUP BY group_key HAVING COUNT(*) > 1", (now,)).fetchall()
        for g in groups:
            members = c.execute(
                "SELECT * FROM notifications WHERE status='pending' AND group_key=? AND due_at <= ? AND severity != 'critical' ORDER BY id",
                (g["group_key"], now)).fetchall()
            worst = max(members, key=lambda m: SEVERITIES.index(m["severity"]))
            lead = members[0]
            lines = [f"{_ICON[m['severity']]} {m['title']}" + (f" — {m['body'].splitlines()[0]}" if m["body"] else "") for m in members]
            body = "\n".join(lines)
            if len(body) > MAX_MESSAGE - 200:
                body = body[: MAX_MESSAGE - 200] + "\n…"   # plain text; render() clips escape-safely
            c.execute(
                "UPDATE notifications SET title=?, body=?, severity=?, suppressed_count = suppressed_count + ? WHERE id=?",
                (f"{len(members)} updates: {g['group_key']}", body, worst["severity"], len(members) - 1, lead["id"]))
            ids = [m["id"] for m in members[1:]]
            c.execute(f"UPDATE notifications SET status='suppressed', merged_into=? WHERE id IN ({','.join('?' * len(ids))})",  # nosec B608
                      [lead["id"], *ids])

    @staticmethod
    def _create_deliveries(c: sqlite3.Connection, now: float, recipients: list[int]) -> None:
        pend = c.execute("SELECT id FROM notifications WHERE status='pending' AND due_at <= ?", (now,)).fetchall()
        for n in pend:
            for uid in recipients:
                c.execute(
                    "INSERT OR IGNORE INTO notification_deliveries(notification_id,user_id,status,attempts,next_attempt_at) "
                    "VALUES (?,?, 'pending', 0, ?)", (n["id"], uid, now))
            if not recipients:
                c.execute("UPDATE notifications SET status='failed' WHERE id=?", (n["id"],))
                ev(log, "notify.no_recipients", logging.WARNING, notification=n["id"])

    async def _recipient_still_eligible(self, user_id: int) -> bool:
        row = await self.db.fetchone(
            "SELECT 1 AS x FROM users u JOIN roles r ON r.name = u.role "
            "WHERE u.telegram_id=? AND u.status='active' "
            "AND r.rank >= (SELECT rank FROM roles WHERE name='admin') "
            "AND NOT EXISTS (SELECT 1 FROM user_settings s WHERE s.user_id=u.telegram_id AND s.key='notify' AND s.value='off')",
            (user_id,))
        return row is not None

    async def _attempt(self, row: Row) -> str:
        attempts = int(row["attempts"]) + 1
        total = int(row.get("total_attempts") or 0) + 1
        # The alert may have been resolved (or merged) after the due list was read: never deliver it now.
        # Re-read both statuses; resolve() already terminal-marked the delivery, so do not overwrite it.
        fresh = await self.db.fetchone(
            "SELECT d.status AS d_status, n.status AS n_status FROM notification_deliveries d "
            "JOIN notifications n ON n.id = d.notification_id WHERE d.id=?", (row["id"],))
        if fresh is None or fresh["d_status"] != "pending" or fresh["n_status"] != "pending":
            return "failed"
        if self.validate_recipients and not await self._recipient_still_eligible(int(row["user_id"])):
            await self._mark(row["id"], "failed", int(row["attempts"]), total,
                             "recipient no longer eligible (removed/blocked/demoted/notifications off)", None, 0)
            return "failed"
        text = render(row["severity"], row["title"], row["body"])
        try:
            await self.limiter.acquire(int(row["user_id"]))
            mid = await self.sender.send(int(row["user_id"]), text)
        except DeliveryRejected as e:
            await self._mark(row["id"], "failed", attempts, total, safe_exc(e), None, 0)
            return "failed"
        except RateLimited as e:
            if total >= MAX_TOTAL_ATTEMPTS:
                await self._mark(row["id"], "failed", attempts - 1, total,
                                 f"rate-limited {total} times, giving up: {safe_exc(e)}", None, 0)
                return "failed"
            # Not the target's fault: don't burn a normal attempt, but total_attempts caps 429 loops.
            await self._mark(row["id"], "pending", attempts - 1, total, safe_exc(e), None,
                             min(max(e.retry_after, 1.0), 3600.0))
            return "retry"
        except Exception as e:
            cls = classify(e)
            if cls.value in ("transient", "rate_limit") and attempts < MAX_ATTEMPTS and total < MAX_TOTAL_ATTEMPTS:
                await self._mark(row["id"], "pending", attempts, total, safe_exc(e), None, min(30 * 2 ** (attempts - 1), 3600))
                return "retry"
            await self._mark(row["id"], "failed", attempts, total, safe_exc(e), None, 0)
            return "failed"
        await self._mark(row["id"], "sent", attempts, total, None, mid, 0)
        return "sent"

    async def _mark(self, delivery_id: int, status: str, attempts: int, total_attempts: int,
                    error: str | None, message_id: int | None, delay: float) -> None:
        now = self.clock()
        await self.db.execute(
            "UPDATE notification_deliveries SET status=?, attempts=?, total_attempts=?, last_error=?, message_id=?, next_attempt_at=?, "
            "sent_at=CASE WHEN ?='sent' THEN ? ELSE sent_at END WHERE id=?",
            (status, attempts, total_attempts, error, message_id, now + delay, status, now, delivery_id))

    @staticmethod
    def _settle(c: sqlite3.Connection, now: float) -> None:
        """A notification is 'sent' once every delivery is terminal and at least one arrived, 'failed' if none did."""
        rows = c.execute(
            "SELECT n.id, SUM(d.status='pending') AS pend, SUM(d.status='sent') AS ok FROM notifications n "
            "JOIN notification_deliveries d ON d.notification_id = n.id WHERE n.status='pending' GROUP BY n.id").fetchall()
        for r in rows:
            if r["pend"]:
                continue
            c.execute("UPDATE notifications SET status=?, sent_at=? WHERE id=?",
                      ("sent" if r["ok"] else "failed", now if r["ok"] else None, r["id"]))

    async def run(self, stop: asyncio.Event, interval: float = 5.0) -> None:
        """Background loop; exceptions are logged, never fatal."""
        while not stop.is_set():
            try:
                await self.flush()
            except Exception as e:
                ev(log, "notify.flush_error", logging.ERROR, error=safe_exc(e))
            try:
                await asyncio.wait_for(stop.wait(), timeout=interval)
            except TimeoutError:
                pass

    # ------------------------------------------------------------------ housekeeping / queries
    async def purge(self, older_than_days: int = 30) -> int:
        """Delete old terminal notifications. 'update.available' history is the memory of which versions were already announced,
        so it is kept for a year (otherwise a purge would re-announce an update nobody acted on)."""
        now = self.clock()
        n = await self.db.execute_rowcount(
            "DELETE FROM notifications WHERE created_at < ? AND status IN ('sent','failed','suppressed','resolved') "
            "AND category NOT LIKE 'update.available%'", (now - older_than_days * 86400,))
        n += await self.db.execute_rowcount(
            "DELETE FROM notifications WHERE created_at < ? AND status IN ('sent','failed','suppressed','resolved') "
            "AND category LIKE 'update.available%'", (now - 365 * 86400,))
        return n

    async def housekeeping(self) -> dict[str, int]:
        return {"notifications": await self.purge()}

    async def recent(self, limit: int = 20) -> list[Row]:
        return await self.db.fetchall(
            "SELECT id, category, severity, title, status, created_at, suppressed_count FROM notifications ORDER BY id DESC LIMIT ?",
            (limit,))

    async def stats(self) -> dict[str, Any]:
        rows = await self.db.fetchall("SELECT status, COUNT(*) AS n FROM notifications GROUP BY status")
        return {r["status"]: r["n"] for r in rows}
