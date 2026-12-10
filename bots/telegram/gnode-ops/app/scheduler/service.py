"""Persistent scheduler (Africa/Cairo by default, DST-safe).

Why it exists: the old bots ran a backup on every restart because "last run" lived in memory. Here the next run time is
stored in SQLite (`schedules.next_run_at`), so a restart changes nothing: the schedule is evaluated against the persisted
value and a run that was missed while the bot was down is, by default, *skipped and recorded* (`missed_policy='skip'`),
never fired just because the process started.

Rules (each has a test):
  * next_run is computed from the spec in the schedule's own time zone; nonexistent local times (DST gap) move forward,
    ambiguous ones (DST overlap) use the first occurrence; interval schedules anchor to the scheduled time, not to
    whenever the tick happened to run, so they do not drift
  * a due schedule is claimed atomically (compare-and-swap on `next_run_at` + the job_run insert in one transaction)
    BEFORE the job starts, so a crash mid-job cannot re-fire it and a duplicate process cannot double-run it
  * one corrupt schedule row (bad spec/params JSON) is disabled and recorded; it never blocks the other schedules
  * a job whose lock is held (previous run still going, or a manual run) is recorded as skipped_busy, not queued;
    the job lock is heartbeated (300s TTL), so a job may run for hours but a crashed holder frees it in minutes
  * handler outcome is typed: return `JobResult`, a `(status, detail)` tuple, an object with `.status`, or raise.
    Plain strings keep working for success details, but a string starting with failed/failure/error/partial (the
    backup engine's `"failed: ..."` / `"partial: ..."`) or containing a non-zero `"N failed"` count is a FAILURE:
    it is recorded failed, an alert is emitted, and no "recovered" is sent
  * a job error is recorded and reported through the event sink; it never stops the scheduler
  * handlers receive the schedule's params and run as Actor.system()
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import re
import sqlite3
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from datetime import time as dtime
from typing import Any, Literal, Protocol
from zoneinfo import ZoneInfo

from app.core.exceptions import Busy, ValidationError
from app.core.redaction import ev, safe_exc
from app.infrastructure.database.db import Database, Row
from app.infrastructure.database.locks import LockLost, LockManager

log = logging.getLogger("scheduler")

MISSED_GRACE_SECONDS = 300
WEEKDAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
JOB_LOCK_TTL = 300.0
JOB_LOCK_HEARTBEAT = 60.0

JobStatus = Literal["success", "failed", "partial"]


@dataclass(frozen=True)
class JobResult:
    """Typed handler outcome. `partial` is recorded as a failed run (job_runs has no partial status)
    and alerted like a failure, with the detail preserved."""

    status: JobStatus = "success"
    detail: str | None = None

    @classmethod
    def ok(cls, detail: str | None = None) -> JobResult:
        return cls("success", detail)

    @classmethod
    def failed(cls, detail: str | None = None) -> JobResult:
        return cls("failed", detail)

    @classmethod
    def partial(cls, detail: str | None = None) -> JobResult:
        return cls("partial", detail)


HandlerResult = str | None | JobResult | tuple[str, str | None] | Any
Handler = Callable[[dict[str, Any]], Awaitable[HandlerResult]]

_FAILURE_PREFIX = re.compile(r"^\s*(failed|failure|error|partial)\b", re.IGNORECASE)
_FAILED_COUNT = re.compile(r"\b([1-9]\d*)\s+failed\b", re.IGNORECASE)


def normalize_result(result: HandlerResult) -> JobResult:
    """Map any supported handler return value to a JobResult (see module docstring)."""
    if result is None:
        return JobResult.ok()
    if isinstance(result, JobResult):
        return result
    if isinstance(result, tuple) and len(result) == 2 and isinstance(result[0], str):
        status = result[0].strip().lower()
        detail = None if result[1] is None else str(result[1])
        if status in ("success", "ok"):
            return JobResult.ok(detail)
        if status == "partial":
            return JobResult.partial(detail)
        return JobResult.failed(detail or f"handler reported status {result[0]!r}")
    status_attr = getattr(result, "status", None)
    if isinstance(status_attr, str):
        detail = getattr(result, "summary", None) or getattr(result, "detail", None)
        return normalize_result((status_attr, None if detail is None else str(detail)))
    text = str(result)
    if _FAILURE_PREFIX.match(text) or _FAILED_COUNT.search(text):
        str_status: JobStatus = "partial" if text.strip().lower().startswith("partial") else "failed"
        return JobResult(str_status, text)
    return JobResult.ok(text)


class EventSink(Protocol):
    async def emit(self, category: str, key: str, severity: str, title: str, body: str = "", group: str | None = None) -> Any: ...
    async def resolve(self, category: str, key: str, title: str, body: str = "") -> Any: ...


@dataclass(frozen=True)
class ScheduleDef:
    id: str
    job_type: str
    spec: dict[str, Any]
    params: dict[str, Any] | None = None
    missed_policy: str = "skip"
    enabled: bool = True


def validate_spec(spec: dict[str, Any]) -> None:
    if not isinstance(spec, dict):
        raise ValidationError(f"schedule spec must be an object, got {type(spec).__name__}")
    kind = spec.get("type")
    if kind in ("daily", "weekly"):
        at = str(spec.get("at", ""))
        try:
            h, m = at.split(":")
            dtime(int(h), int(m))
        except ValueError as e:
            raise ValidationError(f"bad 'at' time {at!r}; expected HH:MM") from e
        if kind == "weekly":
            days = spec.get("days")
            if not isinstance(days, list) or not days or any(d not in WEEKDAYS for d in days):
                raise ValidationError(f"weekly 'days' must be a non-empty list of {WEEKDAYS}")
    elif kind == "interval":
        minutes = spec.get("minutes")
        if not isinstance(minutes, int) or isinstance(minutes, bool) or not 1 <= minutes <= 10080:
            raise ValidationError("interval 'minutes' must be an integer between 1 and 10080")
    else:
        raise ValidationError(f"unknown schedule type {kind!r}")


def _local_to_ts(day: datetime, at: dtime, tz: ZoneInfo) -> float:
    """Local wall time -> UTC timestamp. fold=0 picks the first occurrence of an ambiguous time; a time inside a DST gap is
    normalised forward by round-tripping through UTC."""
    local = datetime.combine(day.date(), at, tzinfo=tz)
    return local.astimezone(UTC).timestamp()


def next_run(spec: dict[str, Any], after: float, tz: ZoneInfo) -> float:
    """The first run strictly after `after`."""
    validate_spec(spec)
    kind = spec["type"]
    if kind == "interval":
        return after + int(spec["minutes"]) * 60
    h, m = (int(x) for x in str(spec["at"]).split(":"))
    at = dtime(h, m)
    base = datetime.fromtimestamp(after, tz)
    for offset in range(0, 9):
        day = base + timedelta(days=offset)
        if kind == "weekly" and WEEKDAYS[day.weekday()] not in spec["days"]:
            continue
        ts = _local_to_ts(day, at, tz)
        if ts > after:
            return ts
    raise ValidationError("could not compute next run")   # unreachable for valid specs


def _anchored_next(spec: dict[str, Any], scheduled: float, now: float, tz: ZoneInfo) -> float:
    """Next run after a firing, anchored to the scheduled time. Intervals advance by whole multiples of the
    interval from `scheduled` (skipping any already past), so a late tick does not shift the phase."""
    if spec.get("type") == "interval":
        step = int(spec["minutes"]) * 60
        if now < scheduled + step:
            return scheduled + step
        return scheduled + step * (math.floor((now - scheduled) / step) + 1)
    return next_run(spec, max(now, scheduled), tz)


class Scheduler:
    def __init__(self, db: Database, locks: LockManager, tz: ZoneInfo, sink: EventSink,
                 clock: Callable[[], float] = time.time) -> None:
        self.db = db
        self.locks = locks
        self.tz = tz
        self.sink = sink
        self.clock = clock
        self._handlers: dict[str, Handler] = {}
        self._tasks: set[asyncio.Task[None]] = set()

    def register(self, job_type: str, handler: Handler) -> None:
        self._handlers[job_type] = handler

    # ------------------------------------------------------------------ definitions
    async def sync(self, defs: list[ScheduleDef]) -> None:
        """Make the table match the declared schedules. An unchanged spec keeps its stored next_run_at (so a restart does
        not move or re-fire it); a changed spec is recomputed from now; schedules no longer declared are disabled, not deleted."""
        for d in defs:
            validate_spec(d.spec)
            if d.missed_policy not in ("skip", "run_once"):
                raise ValidationError(f"bad missed_policy {d.missed_policy!r}")
        now = self.clock()
        tzname = self.tz.key

        def fn(c: Any) -> None:
            declared = {d.id for d in defs}
            for d in defs:
                spec_json = json.dumps(d.spec, sort_keys=True)
                params_json = json.dumps(d.params or {}, sort_keys=True)
                row = c.execute("SELECT spec, timezone, next_run_at FROM schedules WHERE id=?", (d.id,)).fetchone()
                if row is None or row["spec"] != spec_json or row["timezone"] != tzname or row["next_run_at"] is None:
                    nxt = next_run(d.spec, now, self.tz)
                else:
                    nxt = row["next_run_at"]
                c.execute(
                    "INSERT INTO schedules(id,job_type,spec,timezone,enabled,missed_policy,params,next_run_at) VALUES (?,?,?,?,?,?,?,?) "
                    "ON CONFLICT(id) DO UPDATE SET job_type=excluded.job_type, spec=excluded.spec, timezone=excluded.timezone, "
                    "enabled=excluded.enabled, missed_policy=excluded.missed_policy, params=excluded.params, next_run_at=excluded.next_run_at",
                    (d.id, d.job_type, spec_json, tzname, int(d.enabled), d.missed_policy, params_json, nxt))
            for r in c.execute("SELECT id FROM schedules").fetchall():
                if r["id"] not in declared:
                    c.execute("UPDATE schedules SET enabled=0 WHERE id=?", (r["id"],))

        await self.db.tx(fn)

    async def list_schedules(self) -> list[Row]:
        return await self.db.fetchall("SELECT id, job_type, spec, timezone, enabled, missed_policy, last_run_at, next_run_at FROM schedules ORDER BY id")

    async def recent_runs(self, limit: int = 20) -> list[Row]:
        return await self.db.fetchall("SELECT * FROM job_runs ORDER BY id DESC LIMIT ?", (limit,))

    # ------------------------------------------------------------------ execution
    async def tick(self) -> int:
        """Start every schedule that is due. Returns how many jobs were started. Jobs run as background tasks.
        Each schedule is claimed and started independently: one bad row never blocks the rest."""
        now = self.clock()
        due = await self.db.fetchall("SELECT * FROM schedules WHERE enabled=1 AND next_run_at IS NOT NULL AND next_run_at <= ? ORDER BY next_run_at", (now,))
        started = 0
        for s in due:
            try:
                if await self._claim_and_start(s, now):
                    started += 1
            except (ValidationError, ValueError, TypeError, KeyError) as e:
                # Poison pill: corrupt spec/params JSON in the row. Disable + record it once instead of
                # failing every tick (and every other schedule) forever.
                ev(log, "scheduler.bad_schedule", logging.ERROR, schedule=s["id"], error=safe_exc(e))
                await self._disable_bad_schedule(s["id"], now, safe_exc(e))
            except Exception as e:
                ev(log, "scheduler.tick_schedule_error", logging.ERROR, schedule=s["id"], error=safe_exc(e))
        return started

    async def _claim_and_start(self, s: Row, now: float) -> bool:
        spec = json.loads(s["spec"])
        validate_spec(spec)
        params = json.loads(s["params"] or "{}")
        if not isinstance(params, dict):
            raise ValidationError("schedule params must be a JSON object")
        scheduled = float(s["next_run_at"])
        nxt = _anchored_next(spec, scheduled, now, self.tz)
        late = now - scheduled
        missed = late > MISSED_GRACE_SECONDS
        skip = missed and s["missed_policy"] == "skip"

        def claim(c: sqlite3.Connection) -> int | None:
            # Atomic claim: only the process that still sees the old next_run_at wins. The next run is
            # persisted and the job_run created in the same transaction, before the job starts.
            cur = c.execute(
                "UPDATE schedules SET next_run_at=?, last_run_at=? WHERE id=? AND enabled=1 AND next_run_at=?",
                (nxt, now, s["id"], scheduled))
            if cur.rowcount != 1:
                return None
            cur = c.execute(
                "INSERT INTO job_runs(schedule_id, started_at, finished_at, status, detail) VALUES (?,?,?,?,?)",
                (s["id"], now, now if skip else None, "skipped_missed" if skip else "running",
                 f"missed by {int(late)}s while the bot was not running; policy=skip" if skip else None))
            return int(cur.lastrowid or 0)

        run_id = await self.db.tx(claim)
        if run_id is None:
            return False           # another process claimed it (or sync() moved it); not an error
        if skip:
            ev(log, "scheduler.skipped_missed", schedule=s["id"], late_seconds=int(late))
            return False
        task = asyncio.create_task(self._execute(s, run_id, params))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return True

    async def _disable_bad_schedule(self, sid: str, now: float, detail: str) -> None:
        def fn(c: sqlite3.Connection) -> None:
            c.execute("UPDATE schedules SET enabled=0 WHERE id=?", (sid,))
            c.execute("INSERT INTO job_runs(schedule_id, started_at, finished_at, status, detail) VALUES (?,?,?,?,?)",
                      (sid, now, now, "failed", f"disabled: invalid schedule definition: {detail}"[:1000]))

        try:
            await self.db.tx(fn)
        except Exception as e:
            ev(log, "scheduler.disable_failed", logging.ERROR, schedule=sid, error=safe_exc(e))

    async def _execute(self, s: Row, run_id: int, params: dict[str, Any] | None = None) -> None:
        sid = s["id"]
        handler = self._handlers.get(s["job_type"])
        status, detail = "success", None
        try:
            if handler is None:
                raise ValidationError(f"no handler registered for job type {s['job_type']!r}")
            if params is None:
                params = json.loads(s["params"] or "{}")
            async with self.locks.hold_with_heartbeat(f"job:{sid}", ttl=JOB_LOCK_TTL, interval=JOB_LOCK_HEARTBEAT):
                result = normalize_result(await handler(params))
            detail = result.detail
            if result.status == "success":
                await self._sink_resolve(sid)
            else:
                status = "failed"
                detail = detail or f"handler reported {result.status}"
                ev(log, "scheduler.job_failed", logging.ERROR, schedule=sid, error=detail)
                await self._sink_emit(sid, detail)
        except LockLost as e:
            status, detail = "failed", safe_exc(e)
            ev(log, "scheduler.lock_lost", logging.ERROR, schedule=sid, error=detail)
            await self._sink_emit(sid, detail)
        except Busy:
            status, detail = "skipped_busy", "the previous run (or a manual run) is still in progress"
            ev(log, "scheduler.skipped_busy", logging.WARNING, schedule=sid)
        except asyncio.CancelledError:
            await self._finish(run_id, "failed", "cancelled (shutdown)")
            raise
        except Exception as e:
            status, detail = "failed", safe_exc(e)
            ev(log, "scheduler.job_failed", logging.ERROR, schedule=sid, error=detail)
            await self._sink_emit(sid, detail)
        await self._finish(run_id, status, detail)

    async def _sink_emit(self, sid: str, detail: str) -> None:
        # A notification failure must not overwrite the recorded job outcome.
        try:
            await self.sink.emit("scheduler", sid, "error", f"Scheduled job '{sid}' failed", detail)
        except Exception as e:
            ev(log, "scheduler.sink_error", logging.WARNING, schedule=sid, error=safe_exc(e))

    async def _sink_resolve(self, sid: str) -> None:
        try:
            await self.sink.resolve("scheduler", sid, f"Scheduled job '{sid}' recovered")
        except Exception as e:
            ev(log, "scheduler.sink_error", logging.WARNING, schedule=sid, error=safe_exc(e))

    async def _finish(self, run_id: int, status: str, detail: str | None) -> None:
        try:
            await self.db.execute("UPDATE job_runs SET status=?, finished_at=?, detail=? WHERE id=?",
                                  (status, self.clock(), (detail or "")[:1000] or None, run_id))
        except Exception as e:
            ev(log, "scheduler.finish_error", logging.ERROR, run_id=run_id, error=safe_exc(e))

    async def run(self, stop: asyncio.Event, interval: float = 20.0) -> None:
        await self.mark_interrupted()
        while not stop.is_set():
            try:
                await self.tick()
            except Exception as e:
                ev(log, "scheduler.tick_error", logging.ERROR, error=safe_exc(e))
            try:
                await asyncio.wait_for(stop.wait(), timeout=interval)
            except TimeoutError:
                pass
        await self.drain()

    async def mark_interrupted(self) -> int:
        """Job runs still 'running' at start-up belong to a previous process that died."""
        return await self.db.execute_rowcount(
            "UPDATE job_runs SET status='failed', finished_at=?, detail='interrupted: the bot stopped while this job was running' "
            "WHERE status='running'", (self.clock(),))

    async def drain(self, timeout: float = 30.0) -> None:
        """Wait for running jobs, then cancel AND await the rest so the database is never closed
        underneath a job that is still unwinding."""
        if not self._tasks:
            return
        _, pending = await asyncio.wait(set(self._tasks), timeout=timeout)
        for t in pending:
            t.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)

    # ------------------------------------------------------------------ housekeeping
    async def prune_job_runs(self, keep_days: int = 90) -> int:
        """Delete terminal job_runs older than `keep_days` (running rows are never pruned)."""
        return await self.db.prune_job_runs(keep_days, now=self.clock())

    async def housekeeping(self) -> dict[str, int]:
        return {"job_runs": await self.prune_job_runs()}
