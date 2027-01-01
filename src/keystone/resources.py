"""CPU, memory and GPU use of the system and of Keystone's own processes, with a 7-day history.

Everything comes from Linux procfs, which needs no extra privileges or packages. GPU use comes
from the DRM driver's per-client counters (Intel and AMD), so it covers Keystone and the FFmpeg
processes it starts, not other programs on the same GPU.
"""

from __future__ import annotations

import asyncio
import logging
import os
import sqlite3
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from statistics import fmean
from typing import Any

from .history import RESOURCE_RETENTION_MS, HistoryStore
from .history_query import MINUTE_MS

LOG = logging.getLogger(__name__)

SAMPLE_SECONDS = 10.0
_HOUR_MS = 60 * MINUTE_MS
# Time window and chart bucket for each range the dashboard offers.
_RANGES = {
    "1h": (_HOUR_MS, MINUTE_MS),
    "24h": (24 * _HOUR_MS, 5 * MINUTE_MS),
    "7d": (RESOURCE_RETENTION_MS, 30 * MINUTE_MS),
}
# API field -> resource_minute column.
_COLUMNS = {
    "cpu": "cpu",
    "keystoneCpu": "keystone_cpu",
    "memory": "memory",
    "memoryTotal": "memory_total",
    "keystoneMemory": "keystone_memory",
    "gpu": "gpu",
}


@dataclass(frozen=True)
class _EngineCounter:
    """Busy time of one GPU engine for one client: nanoseconds, or cycles out of ``total``."""

    busy: int
    total: int | None
    capacity: int


@dataclass(frozen=True)
class _Reading:
    time: float
    cpu_total: int
    cpu_idle: int
    cpus: int
    memory_total: int
    memory_available: int
    process_ticks: dict[tuple[int, int], int]  # (pid, start time) -> CPU ticks
    process_memory: int
    engines: dict[tuple[str, str], _EngineCounter] | None  # (client, engine); None without a GPU client


def _percent(value: float) -> float:
    return round(min(100.0, max(0.0, value * 100)), 1)


def _parse_drm_client(fdinfo: str) -> tuple[str, dict[str, _EngineCounter]] | None:
    """Parse the kernel's documented drm-usage-stats keys from one fdinfo file."""
    fields: dict[str, str] = {}
    for line in fdinfo.splitlines():
        key, separator, value = line.partition(":")
        if separator and value.strip():
            fields[key] = value.split()[0]  # Drop the unit.
    client = fields.get("drm-client-id")
    if client is None:
        return None
    engines: dict[str, _EngineCounter] = {}
    for key, value in fields.items():
        if key.startswith("drm-cycles-"):  # Intel xe
            engine = key.removeprefix("drm-cycles-")
            total = int(fields[f"drm-total-cycles-{engine}"])
        elif key.startswith("drm-engine-") and not key.startswith("drm-engine-capacity-"):  # Intel i915, AMD
            engine = key.removeprefix("drm-engine-")
            total = None
        else:
            continue
        capacity = int(fields.get(f"drm-engine-capacity-{engine}", "1"))
        engines[engine] = _EngineCounter(int(value), total, capacity)
    return f"{fields.get('drm-pdev', '')}/{client}", engines


class ResourceSampler:
    """Turn two consecutive procfs readings into utilization figures."""

    def __init__(self, proc: Path = Path("/proc"), pid: int | None = None) -> None:
        self._proc = proc
        self._pid = os.getpid() if pid is None else pid
        self._ticks_per_second = os.sysconf("SC_CLK_TCK")
        self._page_size = os.sysconf("SC_PAGE_SIZE")
        self._previous: _Reading | None = None

    def sample(self) -> dict[str, Any] | None:
        """Return use since the previous call, or None for the first one."""
        now = self._read()
        before, self._previous = self._previous, now
        if before is None or now.time <= before.time:
            return None
        elapsed = now.time - before.time
        cpu_delta = now.cpu_total - before.cpu_total
        idle_delta = now.cpu_idle - before.cpu_idle
        # A process missing from the previous reading started since then, so all its time counts.
        ticks = sum(
            max(0, value - before.process_ticks.get(key, 0)) for key, value in now.process_ticks.items()
        )
        engines = self._engine_use(before, now, elapsed)
        return {
            "cpu": _percent(1 - idle_delta / cpu_delta) if cpu_delta > 0 else 0.0,
            "keystoneCpu": _percent(ticks / (elapsed * self._ticks_per_second * now.cpus)),
            "memory": now.memory_total - now.memory_available,
            "memoryTotal": now.memory_total,
            "keystoneMemory": now.process_memory,
            # Engines work in parallel, so the busiest one shows how close the GPU is to its limit.
            "gpu": None if engines is None else max(engines.values(), default=0.0),
            "gpuEngines": engines or {},
        }

    @staticmethod
    def _engine_use(before: _Reading, now: _Reading, elapsed: float) -> dict[str, float] | None:
        if now.engines is None:
            return None
        use: dict[str, float] = {}
        for key, counter in now.engines.items():
            previous = (before.engines or {}).get(key)
            busy = max(0, counter.busy - (previous.busy if previous else 0))
            if counter.total is None:
                available = elapsed * 1e9
            else:
                # The cycle total runs since boot, so a new client has no interval yet.
                available = counter.total - previous.total if previous and previous.total is not None else 0
            share = busy / (available * counter.capacity) if available > 0 else 0.0
            use[key[1]] = use.get(key[1], 0.0) + share
        return {engine: _percent(share) for engine, share in use.items()}

    def _read(self) -> _Reading:
        stat = (self._proc / "stat").read_text(encoding="ascii").splitlines()
        # user nice system idle iowait irq softirq steal; guest time is already part of user.
        cpu = [int(value) for value in stat[0].split()[1:9]]
        meminfo = dict(
            line.split(":", 1) for line in (self._proc / "meminfo").read_text(encoding="ascii").splitlines()
        )
        pids, ticks, memory = self._processes()
        return _Reading(
            time=time.monotonic(),
            cpu_total=sum(cpu),
            cpu_idle=cpu[3] + cpu[4],
            cpus=sum(line.startswith("cpu") for line in stat[1:]) or 1,
            memory_total=int(meminfo["MemTotal"].split()[0]) * 1024,
            memory_available=int(meminfo["MemAvailable"].split()[0]) * 1024,
            process_ticks=ticks,
            process_memory=memory,
            engines=self._engines(pids),
        )

    def _processes(self) -> tuple[list[int], dict[tuple[int, int], int], int]:
        """Find Keystone and its descendants, with their CPU ticks and resident memory."""
        stats: dict[int, list[str]] = {}
        children: dict[int, list[int]] = {}
        for entry in self._proc.iterdir():
            if not entry.name.isdigit():
                continue
            try:
                # The command name may contain spaces and parentheses; the fields follow the last one.
                fields = (entry / "stat").read_text(encoding="utf-8", errors="replace").rpartition(")")[2].split()
            except OSError:
                continue  # It exited.
            pid = int(entry.name)
            stats[pid] = fields
            children.setdefault(int(fields[1]), []).append(pid)
        pids = [self._pid] if self._pid in stats else []
        for pid in pids:
            pids.extend(children.get(pid, ()))
        ticks = {(pid, int(stats[pid][19])): int(stats[pid][11]) + int(stats[pid][12]) for pid in pids}
        return pids, ticks, sum(int(stats[pid][21]) for pid in pids) * self._page_size

    def _engines(self, pids: list[int]) -> dict[tuple[str, str], _EngineCounter] | None:
        counters: dict[tuple[str, str], _EngineCounter] | None = None
        for pid in pids:
            try:
                descriptors = list((self._proc / str(pid) / "fd").iterdir())
            except OSError:
                continue
            for descriptor in descriptors:
                try:
                    if not os.readlink(descriptor).startswith("/dev/dri/"):
                        continue
                    client = _parse_drm_client(
                        (self._proc / str(pid) / "fdinfo" / descriptor.name).read_text(encoding="ascii")
                    )
                except OSError:
                    continue
                if client is None or not client[1]:
                    continue
                # Duplicated descriptors report the same client, so key by client to count it once.
                counters = counters or {}
                counters.update({(client[0], engine): counter for engine, counter in client[1].items()})
        return counters


class ResourceMonitor:
    """Sample resource use in the background and save one average per minute."""

    def __init__(self, history: HistoryStore, sampler: ResourceSampler | None = None) -> None:
        self._history = history
        self._sampler = sampler or ResourceSampler()
        self._current: dict[str, Any] | None = None
        self._minute_ms = 0
        self._samples: list[dict[str, Any]] = []
        self._stopping = asyncio.Event()
        self._task: asyncio.Task[None] | None = None

    def status(self) -> dict[str, Any]:
        return {"supported": self._task is not None, **(self._current or {})}

    def start(self) -> None:
        if sys.platform == "linux" and self._task is None:
            self._stopping.clear()
            self._task = asyncio.create_task(self._run(), name="keystone-resources")

    async def stop(self) -> None:
        # Let a running sample finish: its thread writes to the history database, which closes next.
        self._stopping.set()
        if self._task is not None:
            await self._task
            self._task = None

    async def _run(self) -> None:
        failing = False
        while not self._stopping.is_set():
            try:
                await asyncio.to_thread(self.tick, int(time.time() * 1000))
                failing = False
            except (OSError, sqlite3.Error, ValueError, LookupError) as exc:
                if not failing:
                    LOG.warning("Could not record resource use (%s: %s)", type(exc).__name__, exc)
                failing = True
            try:
                await asyncio.wait_for(self._stopping.wait(), SAMPLE_SECONDS)
            except TimeoutError:
                continue

    def tick(self, now_ms: int) -> None:
        minute_ms = now_ms - now_ms % MINUTE_MS
        sample = self._sampler.sample()
        previous_ms, previous = self._minute_ms, self._samples
        if minute_ms != previous_ms:
            self._minute_ms, self._samples = minute_ms, []
        if sample is not None:
            self._current = sample
            self._samples.append(sample)
        if minute_ms != previous_ms and previous:
            self._history.record_resources(previous_ms, _averages(previous))


def _averages(samples: list[dict[str, Any]]) -> dict[str, float | None]:
    averages: dict[str, float | None] = {}
    for field, column in _COLUMNS.items():
        values = [sample[field] for sample in samples if sample[field] is not None]
        averages[column] = fmean(values) if values else None
    return averages


def _select(function: str) -> str:
    return ", ".join(f"{function}({column}) AS {field}" for field, column in _COLUMNS.items())


def resource_history(store: HistoryStore, window: str) -> dict[str, Any]:
    """Return chart points plus the average and busiest minute of each figure for a time range."""
    if window not in _RANGES:
        raise ValueError("range must be 1h, 24h or 7d")
    duration_ms, bucket_ms = _RANGES[window]
    end_ms = int(time.time() * 1000)
    start_ms = end_ms - duration_ms
    source = "FROM resource_minute WHERE minute_ms >= ?"
    with store.read_connection() as conn:
        points = [
            dict(row)
            for row in conn.execute(
                f"SELECT minute_ms - minute_ms % ? AS time, {_select('AVG')} {source} GROUP BY 1 ORDER BY 1",
                (bucket_ms, start_ms),
            )
        ]
        average = dict(conn.execute(f"SELECT {_select('AVG')} {source}", (start_ms,)).fetchone())
        peak = dict(conn.execute(f"SELECT {_select('MAX')} {source}", (start_ms,)).fetchone())
    return {
        "range": window,
        "startMs": start_ms,
        "endMs": end_ms,
        "bucketMs": bucket_ms,
        "points": points,
        "average": average,
        "peak": peak,
    }
