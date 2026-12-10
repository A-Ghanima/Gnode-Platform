"""Host overview and threshold alerts, read from /proc and statvfs (no extra agent, no Docker access).

Inside a container /proc/meminfo, /proc/loadavg, /proc/uptime and /proc/stat describe the HOST (they are not namespaced), which is
what a server overview wants. Disk usage is reported for the paths given (mount the host paths read-only to see them).
Alerts: memory/disk above the threshold; CPU only when above it for several consecutive samples (a spike is not an incident).
They resolve with hysteresis (5 points below the threshold) so a value hovering at the limit does not flap.

Alert state (which keys are active, the sustained-CPU count) is persisted in `system_alert_state` when a `db` is
passed, so a restart neither forgets to resolve a cleared alert nor re-alerts from scratch; without a db it is
in-memory only (tests / standalone use). A disk path that disappears (unmounted / removed from config) resolves
its alert instead of leaving it active forever. Paths on the same filesystem (same `st_dev`) are reported once.
Concurrent `snapshot()` calls are serialised so they cannot corrupt each other's CPU baseline.
"""

from __future__ import annotations

import asyncio
import logging
import os
import sqlite3
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from app.core.config import AlertThresholds
from app.core.redaction import ev, safe_exc
from app.services.backup_manager.engine import EventSink, NullSink

if TYPE_CHECKING:
    from app.infrastructure.database.db import Database

log = logging.getLogger("system_monitor")
CPU_SUSTAINED_SAMPLES = 3
HYSTERESIS = 5.0


@dataclass(frozen=True)
class DiskUsage:
    path: str
    total: int
    used: int
    percent: float


@dataclass(frozen=True)
class PowerState:
    ac_online: bool | None          # None = no AC adapter found (desktop / not mounted)
    battery_percent: float | None   # None = no battery found
    battery_status: str = ""        # Charging / Discharging / Full / ...


@dataclass(frozen=True)
class Snapshot:
    cpu_percent: float
    load: tuple[float, float, float]
    cpus: int
    mem_total: int
    mem_available: int
    mem_percent: float
    swap_total: int
    swap_used: int
    uptime_seconds: float
    disks: tuple[DiskUsage, ...]
    power: PowerState = PowerState(None, None)


def _meminfo(text: str) -> dict[str, int]:
    out: dict[str, int] = {}
    for line in text.splitlines():
        k, _, v = line.partition(":")
        parts = v.split()
        if parts and parts[0].isdigit():
            out[k] = int(parts[0]) * (1024 if len(parts) > 1 and parts[1].lower() == "kb" else 1)
    return out


def _cpu_times(text: str) -> tuple[int, int]:
    """(busy, total) jiffies from the aggregate 'cpu' line of /proc/stat."""
    for line in text.splitlines():
        if line.startswith("cpu "):
            v = [int(x) for x in line.split()[1:]]
            idle = v[3] + (v[4] if len(v) > 4 else 0)          # idle + iowait
            total = sum(v[:8]) if len(v) >= 8 else sum(v)
            return total - idle, total
    raise ValueError("no cpu line in /proc/stat")


class SystemMonitor:
    def __init__(self, *, disk_paths: list[str], thresholds: AlertThresholds, events: EventSink | None = None,
                 proc_root: Path = Path("/proc"), sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
                 statvfs: Callable[[str], os.statvfs_result] = os.statvfs,
                 stat: Callable[[str], os.stat_result] = os.stat,
                 db: Database | None = None, power_root: Path | None = None) -> None:
        """Pass `db` to persist alert state across restarts (bootstrap should)."""
        self.disk_paths, self.th = disk_paths, thresholds
        self.events: EventSink = events or NullSink()
        self.proc, self.sleep, self.statvfs, self.stat = proc_root, sleep, statvfs, stat
        self.db = db
        # Host sysfs bind-mounted read-only by compose at /host-sys (power_supply entries are
        # symlinks into /sys/devices, so mounting the subdir alone gives dangling links).
        # Fall back to the container's own sysfs (works when run on the host directly).
        self.power_root = power_root or next(
            (c for c in (Path("/host-sys/class/power_supply"), Path("/host-power"),
                         Path("/sys/class/power_supply")) if c.is_dir()),
            Path("/sys/class/power_supply"))
        self._last_cpu: tuple[int, int] | None = None
        self._cpu_high = 0
        self._active: set[str] = set()
        self._known_keys: set[str] = set()
        self._state_loaded = db is None
        self._snapshot_lock = asyncio.Lock()
        self._evaluate_lock = asyncio.Lock()

    def _read(self, name: str) -> str:
        return (self.proc / name).read_text()

    async def snapshot(self) -> Snapshot:
        # Serialised: the CPU baseline is shared state; two concurrent snapshots would otherwise
        # each compute against a baseline the other just moved.
        async with self._snapshot_lock:
            return await self._snapshot_locked()

    async def _snapshot_locked(self) -> Snapshot:
        busy, total = _cpu_times(self._read("stat"))
        if self._last_cpu is None:
            await self.sleep(0.25)
            self._last_cpu = (busy, total)
            busy, total = _cpu_times(self._read("stat"))
        (pb, pt), self._last_cpu = self._last_cpu, (busy, total)
        cpu = 100.0 * (busy - pb) / (total - pt) if total > pt else 0.0
        mi = _meminfo(self._read("meminfo"))
        mt, ma = mi.get("MemTotal", 0), mi.get("MemAvailable", mi.get("MemFree", 0))
        la = self._read("loadavg").split()
        disks: list[DiskUsage] = []
        seen_dev: set[int] = set()
        seen_path: set[str] = set()
        for p in self.disk_paths:
            if p in seen_path:
                continue
            seen_path.add(p)
            try:
                dev = self.stat(p).st_dev
            except OSError:
                dev = None
            if dev is not None:
                if dev in seen_dev:
                    continue            # same filesystem via another path: one entry, one alert
                seen_dev.add(dev)
            try:
                s = self.statvfs(p)
            except OSError:
                continue
            tot, free = s.f_blocks * s.f_frsize, s.f_bavail * s.f_frsize
            used = tot - s.f_bfree * s.f_frsize
            denom = used + free
            disks.append(DiskUsage(p, tot, used, 100.0 * used / denom if denom else 0.0))
        return Snapshot(
            cpu_percent=round(max(0.0, min(cpu, 100.0)), 1), load=(float(la[0]), float(la[1]), float(la[2])), cpus=os.cpu_count() or 1,
            mem_total=mt, mem_available=ma, mem_percent=round(100.0 * (mt - ma) / mt, 1) if mt else 0.0,
            swap_total=mi.get("SwapTotal", 0), swap_used=mi.get("SwapTotal", 0) - mi.get("SwapFree", 0),
            uptime_seconds=float(self._read("uptime").split()[0]), disks=tuple(disks), power=self.power_state())

    def power_state(self) -> PowerState:
        """Read AC adapter + battery from sysfs. Missing/unreadable entries -> None, never raises."""
        ac: bool | None = None
        pct: float | None = None
        status = ""
        try:
            entries = sorted(self.power_root.iterdir())
        except OSError:
            return PowerState(None, None)
        for entry in entries:
            def read(name: str, _e: Path = entry) -> str:
                try:
                    return (_e / name).read_text().strip()
                except OSError:
                    return ""
            kind = read("type")
            if kind == "Mains":
                online = read("online")
                if online in ("0", "1"):
                    ac = ac or online == "1" if ac is not None else online == "1"
            elif kind == "Battery":
                cap = read("capacity")
                if cap.isdigit():
                    pct = float(cap) if pct is None else min(pct, float(cap))
                status = read("status") or status
        return PowerState(ac, pct, status)

    async def evaluate_power(self) -> PowerState:
        """Charger/battery alerts only (cheap; runs every minute). Resolves on reconnect."""
        async with self._evaluate_lock:
            await self._load_state()
            power = self.power_state()
            try:
                if power.ac_online is False:
                    sev = "critical"  # no notification group-window delay: unplugged means act now
                    batt = f" Battery {power.battery_percent:.0f}%." if power.battery_percent is not None else ""
                    await self.events.emit("system", "power:ac", sev,
                                           "Charger disconnected — server is on battery", batt.strip())
                    self._active.add("power:ac")
                elif power.ac_online is True and "power:ac" in self._active:
                    batt = f" Battery {power.battery_percent:.0f}%." if power.battery_percent is not None else ""
                    await self.events.resolve("system", "power:ac", f"Charger reconnected.{batt}")
                    self._active.discard("power:ac")
                low = (power.battery_percent is not None and power.battery_percent <= self.th.battery_percent
                       and power.ac_online is not True)
                if low:
                    await self.events.emit("system", "power:battery", "critical",
                                           f"Battery low: {power.battery_percent:.0f}%",
                                           "Plug in the charger before the server dies.")
                    self._active.add("power:battery")
                elif "power:battery" in self._active and (power.ac_online is True or power.battery_percent is None
                                                          or power.battery_percent > self.th.battery_percent + HYSTERESIS):
                    await self.events.resolve("system", "power:battery", "Battery no longer low")
                    self._active.discard("power:battery")
            finally:
                self._known_keys |= {"power:ac", "power:battery"}
                await self._save_state()
            return power

    # ------------------------------------------------------------------ persisted alert state
    async def _load_state(self) -> None:
        if self._state_loaded or self.db is None:
            return
        self._state_loaded = True
        try:
            rows = await self.db.fetchall("SELECT key, active, consecutive FROM system_alert_state")
        except Exception as e:
            ev(log, "monitor.state_load_failed", logging.WARNING, error=safe_exc(e))
            return
        for r in rows:
            self._known_keys.add(r["key"])
            if r["active"]:
                self._active.add(r["key"])
            if r["key"] == "cpu":
                self._cpu_high = int(r["consecutive"] or 0)

    async def _save_state(self) -> None:
        if self.db is None:
            return
        now = time.time()
        keys = self._known_keys | set(self._active) | {"cpu", "memory"} | {f"disk:{p}" for p in self.disk_paths}

        disk_keys = tuple(f"disk:{p}" for p in self.disk_paths)

        def fn(c: sqlite3.Connection) -> None:
            for key in keys:
                c.execute(
                    "INSERT INTO system_alert_state(key, active, consecutive, updated_at) VALUES (?,?,?,?) "
                    "ON CONFLICT(key) DO UPDATE SET active=excluded.active, consecutive=excluded.consecutive, "
                    "updated_at=excluded.updated_at",
                    (key, int(key in self._active), self._cpu_high if key == "cpu" else 0, now))
            # Forget rows for disks no longer configured and no longer active.
            if disk_keys:
                placeholders = ",".join("?" * len(disk_keys))
                c.execute(
                    f"DELETE FROM system_alert_state WHERE active=0 AND key LIKE 'disk:%' AND key NOT IN ({placeholders})",  # nosec B608 - ? placeholders only
                    disk_keys)
            else:
                c.execute("DELETE FROM system_alert_state WHERE active=0 AND key LIKE 'disk:%'")

        try:
            await self.db.tx(fn)
        except Exception as e:
            ev(log, "monitor.state_save_failed", logging.WARNING, error=safe_exc(e))

    async def evaluate(self) -> Snapshot:
        async with self._evaluate_lock:
            await self._load_state()
            s = await self.snapshot()
            self._cpu_high = self._cpu_high + 1 if s.cpu_percent >= self.th.cpu_percent else 0
            checks: list[tuple[str, str, float, float, bool]] = [
                ("cpu", "CPU", s.cpu_percent, self.th.cpu_percent, self._cpu_high >= CPU_SUSTAINED_SAMPLES),
                ("memory", "Memory", s.mem_percent, self.th.memory_percent, s.mem_percent >= self.th.memory_percent)]
            checks += [(f"disk:{d.path}", f"Disk {d.path}", d.percent, self.th.disk_percent, d.percent >= self.th.disk_percent) for d in s.disks]
            try:
                present = {key for key, *_ in checks}
                # A disk that vanished (unmount / config change) must not leave its alert active forever.
                for key in sorted(k for k in self._active - present if not k.startswith("power:")):
                    label = f"Disk {key.removeprefix('disk:')}" if key.startswith("disk:") else key
                    await self.events.resolve("system", key, f"{label} no longer monitored")
                    self._active.discard(key)
                for key, label, value, limit, firing in checks:
                    if firing:
                        sev = "critical" if value >= min(100.0, limit + 5) else "error"
                        await self.events.emit("system", key, sev, f"{label} at {value:.0f}%", f"Threshold {limit:.0f}%.")
                        self._active.add(key)
                    elif key in self._active and value < limit - HYSTERESIS:
                        await self.events.resolve("system", key, f"{label} back to normal ({value:.0f}%)")
                        self._active.discard(key)
            finally:
                await self._save_state()
            return s
