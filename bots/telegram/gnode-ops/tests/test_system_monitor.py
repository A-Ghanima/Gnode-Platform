from __future__ import annotations

import os
from pathlib import Path

import pytest

from app.core.config import AlertThresholds
from app.services.system_monitor import SystemMonitor
from tests.update_helpers import Events


def write_proc(root: Path, *, busy: int, idle: int, mem_total: int = 8_000_000, mem_avail: int = 4_000_000) -> None:
    root.mkdir(parents=True, exist_ok=True)
    (root / "stat").write_text(f"cpu  {busy} 0 0 {idle} 0 0 0 0 0 0\ncpu0 1 1 1 1 0 0 0 0 0 0\n")
    (root / "meminfo").write_text(f"MemTotal: {mem_total} kB\nMemFree: 1 kB\nMemAvailable: {mem_avail} kB\nSwapTotal: 1000 kB\nSwapFree: 400 kB\n")
    (root / "loadavg").write_text("0.50 0.40 0.30 1/200 999\n")
    (root / "uptime").write_text("90061.50 1000.00\n")


def fake_statvfs(percent: float):  # type: ignore[no-untyped-def]
    def f(path: str) -> os.statvfs_result:
        total = 1000
        used = int(total * percent / 100)
        return os.statvfs_result((4096, 4096, total, total - used, total - used, 0, 0, 0, 0, 255))
    return f


def monitor(tmp: Path, ev: Events, disk: float = 50.0, **th: float) -> SystemMonitor:
    async def nosleep(_: float) -> None:
        return None

    return SystemMonitor(disk_paths=["/data"], thresholds=AlertThresholds(**th) if th else AlertThresholds(cpu_percent=90, memory_percent=90, disk_percent=90),
                         events=ev, proc_root=tmp / "proc", sleep=nosleep, statvfs=fake_statvfs(disk))


async def test_snapshot_parses_proc_and_disk(tmp_path: Path) -> None:
    write_proc(tmp_path / "proc", busy=100, idle=900)
    m = monitor(tmp_path, Events(), disk=42)
    s = await m.snapshot()
    assert s.mem_total == 8_000_000 * 1024 and s.mem_percent == 50.0 and s.load == (0.5, 0.4, 0.3)
    assert s.swap_used == 600 * 1024 and s.uptime_seconds == pytest.approx(90061.5)
    assert s.disks[0].path == "/data" and s.disks[0].percent == pytest.approx(42.0, abs=0.5)
    write_proc(tmp_path / "proc", busy=300, idle=1000)                 # +200 busy, +100 idle -> 66.7%
    assert (await m.snapshot()).cpu_percent == pytest.approx(66.7, abs=0.1)


async def test_cpu_spike_is_not_an_alert_but_sustained_load_is(tmp_path: Path) -> None:
    ev = Events()
    m = monitor(tmp_path, ev)
    busy, idle = 0, 0
    for i in range(5):
        busy, idle = busy + 100, idle + 1                              # ~99% busy per sample
        write_proc(tmp_path / "proc", busy=busy, idle=idle)
        await m.evaluate()
        if i < 2:
            assert not any(k == "cpu" for _, k, _ in ev.emitted)
    assert any(k == "cpu" for _, k, _ in ev.emitted)
    write_proc(tmp_path / "proc", busy=busy + 1, idle=idle + 1000)
    await m.evaluate()
    assert ("system", "cpu") in ev.resolved


async def test_memory_and_disk_alerts_with_hysteresis(tmp_path: Path) -> None:
    ev = Events()
    write_proc(tmp_path / "proc", busy=1, idle=100, mem_avail=400_000)           # 95% used
    m = monitor(tmp_path, ev, disk=96)
    await m.evaluate()
    assert {k for _, k, _ in ev.emitted} == {"memory", "disk:/data"} and all(sev == "critical" for _, _, sev in ev.emitted)
    write_proc(tmp_path / "proc", busy=2, idle=200, mem_avail=1_000_000)         # 87.5%: below threshold but inside hysteresis
    m.statvfs = fake_statvfs(88)
    await m.evaluate()
    assert ev.resolved == []
    write_proc(tmp_path / "proc", busy=3, idle=300, mem_avail=4_000_000)
    m.statvfs = fake_statvfs(50)
    await m.evaluate()
    assert {k for _, k in ev.resolved} == {"memory", "disk:/data"}


async def test_missing_disk_path_is_skipped(tmp_path: Path) -> None:
    write_proc(tmp_path / "proc", busy=1, idle=1)

    def bad(_: str) -> os.statvfs_result:
        raise FileNotFoundError

    m = monitor(tmp_path, Events())
    m.statvfs = bad
    assert (await m.snapshot()).disks == ()


# ------------------------------------------------------------------ charger / battery (laptop server)
def _power_tree(tmp_path: Path, ac: str | None, capacity: str | None, status: str = "Discharging") -> Path:
    root = tmp_path / "power"
    if ac is not None:
        d = root / "AC"
        d.mkdir(parents=True)
        (d / "type").write_text("Mains")
        (d / "online").write_text(ac)
    if capacity is not None:
        d = root / "BAT0"
        d.mkdir(parents=True, exist_ok=True)
        (d / "type").write_text("Battery")
        (d / "capacity").write_text(capacity)
        (d / "status").write_text(status)
    return root


async def test_charger_disconnect_alerts_and_reconnect_resolves(tmp_path: Path) -> None:
    from app.core.config import AlertThresholds
    from app.services.system_monitor.service import SystemMonitor
    from tests.backup_helpers import Sink
    sink = Sink()
    root = _power_tree(tmp_path, "0", "73")
    mon = SystemMonitor(disk_paths=[], thresholds=AlertThresholds(), events=sink, power_root=root)
    state = await mon.evaluate_power()
    assert state.ac_online is False and state.battery_percent == 73
    assert any(e[1] == "power:ac" and "Charger disconnected" in e[3] for e in sink.emitted)
    (root / "AC" / "online").write_text("1")
    await mon.evaluate_power()
    assert any(e[1] == "power:ac" for e in sink.resolved)


async def test_low_battery_critical_and_no_battery_no_alert(tmp_path: Path) -> None:
    from app.core.config import AlertThresholds
    from app.services.system_monitor.service import SystemMonitor
    from tests.backup_helpers import Sink
    sink = Sink()
    mon = SystemMonitor(disk_paths=[], thresholds=AlertThresholds(battery_percent=20),
                        events=sink, power_root=_power_tree(tmp_path, "0", "15"))
    await mon.evaluate_power()
    assert any(e[1] == "power:battery" and e[2] == "critical" for e in sink.emitted)
    sink2 = Sink()
    mon2 = SystemMonitor(disk_paths=[], thresholds=AlertThresholds(), events=sink2,
                         power_root=tmp_path / "missing")
    state = await mon2.evaluate_power()
    assert state.ac_online is None and not sink2.emitted
