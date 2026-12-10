from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from app.core.exceptions import ValidationError
from app.infrastructure.database.db import Database
from app.infrastructure.database.locks import LockManager
from app.scheduler import ScheduleDef, Scheduler, next_run
from tests.conftest import FakeClock

CAIRO = ZoneInfo("Africa/Cairo")


def ts(y: int, mo: int, d: int, h: int, mi: int, tz: ZoneInfo = CAIRO) -> float:
    return datetime(y, mo, d, h, mi, tzinfo=tz).timestamp()


class Sink:
    def __init__(self) -> None:
        self.events: list[tuple[str, str, str]] = []

    async def emit(self, category: str, key: str, severity: str, title: str, body: str = "", group: str | None = None) -> None:
        self.events.append(("emit", key, severity))

    async def resolve(self, category: str, key: str, title: str, body: str = "") -> None:
        self.events.append(("resolve", key, ""))


async def wait_idle(s: Scheduler) -> None:
    while s._tasks:
        await asyncio.gather(*list(s._tasks))


def test_daily_next_run_same_day_and_next_day() -> None:
    spec = {"type": "daily", "at": "02:00"}
    assert next_run(spec, ts(2026, 12, 7, 1, 0), CAIRO) == ts(2026, 12, 7, 2, 0)
    assert next_run(spec, ts(2026, 12, 7, 2, 0), CAIRO) == ts(2026, 12, 8, 2, 0)    # strictly after


def test_daily_follows_local_time_across_dst() -> None:
    ny = ZoneInfo("America/New_York")
    spec = {"type": "daily", "at": "02:00"}
    before = ts(2026, 3, 7, 3, 0, ny)
    nxt = next_run(spec, before, ny)
    assert datetime.fromtimestamp(nxt, ny).strftime("%m-%d %H:%M") == "03-08 03:00"   # 02:00 does not exist on 8 Mar: moves forward
    nxt2 = next_run(spec, nxt, ny)
    assert datetime.fromtimestamp(nxt2, ny).strftime("%m-%d %H:%M") == "03-09 02:00"


def test_ambiguous_time_uses_first_occurrence() -> None:
    ny = ZoneInfo("America/New_York")
    nxt = next_run({"type": "daily", "at": "01:30"}, ts(2026, 11, 1, 0, 0, ny), ny)
    assert datetime.fromtimestamp(nxt, UTC).hour == 5          # 01:30 EDT = 05:30 UTC (first occurrence)


def test_weekly_and_interval() -> None:
    mon_after = next_run({"type": "weekly", "days": ["mon"], "at": "09:00"}, ts(2026, 12, 7, 10, 0), CAIRO)   # 2026-12-07 is a Monday
    assert datetime.fromtimestamp(mon_after, CAIRO).strftime("%a %d %H:%M") == "Mon 14 09:00"
    assert next_run({"type": "interval", "minutes": 30}, 1000.0, CAIRO) == 2800.0


@pytest.mark.parametrize("spec", [{"type": "daily", "at": "25:00"}, {"type": "daily"}, {"type": "weekly", "at": "01:00", "days": ["xyz"]},
                                  {"type": "interval", "minutes": 0}, {"type": "interval", "minutes": True}, {"type": "cron"}, {}])
def test_invalid_specs_rejected(spec: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        next_run(spec, 0.0, CAIRO)


async def make(db: Database, clock: FakeClock) -> tuple[Scheduler, Sink, list[dict[str, Any]]]:
    sink = Sink()
    calls: list[dict[str, Any]] = []
    s = Scheduler(db, LockManager(db), CAIRO, sink, clock)

    async def job(params: dict[str, Any]) -> str:
        calls.append(params)
        return "done"

    s.register("backup", job)
    return s, sink, calls


async def test_restart_does_not_fire_or_move_the_schedule(db: Database, clock: FakeClock) -> None:
    clock.t = ts(2026, 12, 7, 12, 0)
    s, _, calls = await make(db, clock)
    defs = [ScheduleDef("daily-backup", "backup", {"type": "daily", "at": "02:00"})]
    await s.sync(defs)
    first = (await s.list_schedules())[0]["next_run_at"]
    assert first == ts(2026, 12, 8, 2, 0)
    clock.advance(600)
    s2, _, calls2 = await make(db, clock)          # "restart"
    await s2.sync(defs)
    assert (await s2.list_schedules())[0]["next_run_at"] == first
    assert await s2.tick() == 0 and calls == [] and calls2 == []     # nothing runs just because the process started


async def test_due_job_runs_once_and_next_run_is_advanced(db: Database, clock: FakeClock) -> None:
    clock.t = ts(2026, 12, 7, 1, 0)
    s, sink, calls = await make(db, clock)
    await s.sync([ScheduleDef("b", "backup", {"type": "daily", "at": "02:00"}, params={"kind": "full"})])
    clock.t = ts(2026, 12, 7, 2, 0) + 5
    assert await s.tick() == 1
    await wait_idle(s)
    assert calls == [{"kind": "full"}]
    assert await s.tick() == 0                      # not re-fired
    row = (await s.list_schedules())[0]
    assert row["next_run_at"] == ts(2026, 12, 8, 2, 0)
    run = (await s.recent_runs())[0]
    assert run["status"] == "success" and run["detail"] == "done"
    assert ("resolve", "b", "") in sink.events


async def test_missed_run_is_skipped_by_default_and_recorded(db: Database, clock: FakeClock) -> None:
    clock.t = ts(2026, 12, 7, 1, 0)
    s, _, calls = await make(db, clock)
    await s.sync([ScheduleDef("b", "backup", {"type": "daily", "at": "02:00"})])
    clock.t = ts(2026, 12, 7, 9, 0)                 # bot was down at 02:00
    assert await s.tick() == 0 and calls == []
    assert (await s.recent_runs())[0]["status"] == "skipped_missed"
    assert (await s.list_schedules())[0]["next_run_at"] == ts(2026, 12, 8, 2, 0)


async def test_run_once_policy_runs_a_missed_job(db: Database, clock: FakeClock) -> None:
    clock.t = ts(2026, 12, 7, 1, 0)
    s, _, calls = await make(db, clock)
    await s.sync([ScheduleDef("b", "backup", {"type": "daily", "at": "02:00"}, missed_policy="run_once")])
    clock.t = ts(2026, 12, 7, 9, 0)
    assert await s.tick() == 1
    await wait_idle(s)
    assert len(calls) == 1


async def test_failure_is_recorded_reported_and_does_not_stop_the_scheduler(db: Database, clock: FakeClock) -> None:
    clock.t = ts(2026, 12, 7, 1, 0)
    s, sink, _ = await make(db, clock)

    async def bad(params: dict[str, Any]) -> str:
        raise RuntimeError("password=hunter2hunter2 exploded")

    s.register("bad", bad)
    await s.sync([ScheduleDef("x", "bad", {"type": "interval", "minutes": 1})])
    clock.advance(61)
    await s.tick()
    await wait_idle(s)
    run = (await s.recent_runs())[0]
    assert run["status"] == "failed" and "hunter2hunter2" not in run["detail"]
    assert ("emit", "x", "error") in sink.events
    clock.advance(61)
    assert await s.tick() == 1                       # keeps scheduling


async def test_busy_lock_skips_instead_of_overlapping(db: Database, clock: FakeClock) -> None:
    clock.t = ts(2026, 12, 7, 1, 0)
    s, _, calls = await make(db, clock)
    await s.sync([ScheduleDef("b", "backup", {"type": "interval", "minutes": 1})])
    await LockManager(db).acquire("job:b", ttl=3600, owner="manual")
    clock.advance(61)
    await s.tick()
    await wait_idle(s)
    assert calls == [] and (await s.recent_runs())[0]["status"] == "skipped_busy"


async def test_changed_spec_is_recomputed_and_removed_schedule_disabled(db: Database, clock: FakeClock) -> None:
    clock.t = ts(2026, 12, 7, 1, 0)
    s, _, _ = await make(db, clock)
    await s.sync([ScheduleDef("a", "backup", {"type": "daily", "at": "02:00"}), ScheduleDef("b", "backup", {"type": "daily", "at": "03:00"})])
    await s.sync([ScheduleDef("a", "backup", {"type": "daily", "at": "04:00"})])
    rows = {r["id"]: r for r in await s.list_schedules()}
    assert rows["a"]["next_run_at"] == ts(2026, 12, 7, 4, 0)
    assert rows["b"]["enabled"] == 0


async def test_interrupted_runs_are_marked_failed_at_startup(db: Database, clock: FakeClock) -> None:
    s, _, _ = await make(db, clock)
    await s.sync([ScheduleDef("a", "backup", {"type": "interval", "minutes": 5})])
    await db.execute("INSERT INTO job_runs(schedule_id, started_at, status) VALUES ('a', 1, 'running')")
    assert await s.mark_interrupted() == 1
    assert (await s.recent_runs())[0]["status"] == "failed"
