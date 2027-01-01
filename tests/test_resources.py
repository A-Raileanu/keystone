"""Resource use comes from procfs deltas and is kept as one average per minute for 7 days."""

import os
import sqlite3
import sys
import time
from contextlib import closing
from pathlib import Path

import pytest
from aiohttp.test_utils import TestClient, TestServer

from keystone import resources
from keystone.history import RESOURCE_RETENTION_MS, HistoryStore
from keystone.history_query import MINUTE_MS
from keystone.resources import ResourceMonitor, ResourceSampler
from keystone.web_ui import create_status_app

HZ = os.sysconf("SC_CLK_TCK")
PAGE = os.sysconf("SC_PAGE_SIZE")
SAMPLE = {
    "cpu": 40.0,
    "keystoneCpu": 20.0,
    "memory": 600,
    "memoryTotal": 1000,
    "keystoneMemory": 200,
    "gpu": 30.0,
    "gpuEngines": {"render": 30.0},
}


class FakeProc:
    def __init__(self, root: Path) -> None:
        self.root = root
        (root / "meminfo").write_text("MemTotal: 1000 kB\nMemFree: 100 kB\nMemAvailable: 400 kB\n")

    def cpu(self, busy: int, idle: int) -> None:
        (self.root / "stat").write_text(f"cpu  {busy} 0 0 {idle} 0 0 0 0 0 0\ncpu0 0\ncpu1 0\nintr 5\n")

    def process(self, pid: int, parent: int, ticks: int, pages: int = 0) -> None:
        path = self.root / str(pid)
        path.mkdir(exist_ok=True)
        fields = ["S", str(parent), *["0"] * 9, str(ticks), "0", *["0"] * 6, "7", "0", str(pages)]
        (path / "stat").write_text(f"{pid} (ff (mpeg) x) {' '.join(fields)}\n")

    def gpu(self, pid: int, descriptor: int, text: str) -> None:
        for name in ("fd", "fdinfo"):
            (self.root / str(pid) / name).mkdir(exist_ok=True)
        link = self.root / str(pid) / "fd" / str(descriptor)
        if not link.is_symlink():
            link.symlink_to("/dev/dri/renderD128")
        (self.root / str(pid) / "fdinfo" / str(descriptor)).write_text(text)


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch):
    now = [100.0]
    monkeypatch.setattr(resources.time, "monotonic", lambda: now[0])
    return now


def i915(client: int, render: int, video: int) -> str:
    return (
        f"pos:\t0\ndrm-driver:\ti915\ndrm-pdev:\t0000:00:02.0\ndrm-client-id:\t{client}\n"
        f"drm-engine-render:\t{render} ns\ndrm-engine-video:\t{video} ns\ndrm-engine-capacity-video:\t2\n"
    )


def test_sampler_counts_keystone_and_its_descendants(tmp_path: Path, clock: list[float]) -> None:
    proc = FakeProc(tmp_path)
    proc.cpu(busy=1000, idle=1000)
    proc.process(10, 1, ticks=500, pages=3)
    proc.process(11, 10, ticks=100, pages=2)
    proc.process(99, 1, ticks=0, pages=50)
    sampler = ResourceSampler(tmp_path, pid=10)
    assert sampler.sample() is None

    clock[0] += 10
    proc.cpu(busy=1000 + 5 * HZ, idle=1000 + 15 * HZ)
    proc.process(10, 1, ticks=500 + HZ, pages=3)
    proc.process(11, 10, ticks=100 + 2 * HZ, pages=2)
    proc.process(12, 11, ticks=HZ, pages=1)  # A grandchild that started since the last reading.
    proc.process(99, 1, ticks=9 * HZ, pages=50)  # Another program.

    assert sampler.sample() == {
        "cpu": 25.0,
        "keystoneCpu": 20.0,  # 4 of the 20 CPU seconds two cores had.
        "memory": 600 * 1024,
        "memoryTotal": 1000 * 1024,
        "keystoneMemory": 6 * PAGE,
        "gpu": None,
        "gpuEngines": {},
    }


def test_sampler_reports_the_busiest_gpu_engine(tmp_path: Path, clock: list[float]) -> None:
    proc = FakeProc(tmp_path)
    proc.cpu(busy=1, idle=1)
    proc.process(10, 1, ticks=0)
    proc.process(11, 10, ticks=0)
    proc.gpu(10, 5, i915(1, render=0, video=0))
    proc.gpu(10, 6, i915(1, render=0, video=0))  # A duplicated descriptor for the same client.
    sampler = ResourceSampler(tmp_path, pid=10)
    sampler.sample()

    clock[0] += 10
    second = 1_000_000_000
    for descriptor in (5, 6):
        proc.gpu(10, descriptor, i915(1, render=3 * second, video=0))
    proc.gpu(11, 4, i915(2, render=second, video=4 * second))

    sample = sampler.sample()
    assert sample is not None
    assert sample["gpuEngines"] == {"render": 40.0, "video": 20.0}
    assert sample["gpu"] == 40.0


def test_sampler_reads_xe_cycle_counters(tmp_path: Path, clock: list[float]) -> None:
    def xe(busy: int, total: int) -> str:
        return f"drm-client-id:\t3\ndrm-cycles-rcs:\t{busy}\ndrm-total-cycles-rcs:\t{total}\n"

    proc = FakeProc(tmp_path)
    proc.cpu(busy=1, idle=1)
    proc.process(10, 1, ticks=0)
    sampler = ResourceSampler(tmp_path, pid=10)
    sampler.sample()
    use = []
    for busy, total in ((500, 10_000), (750, 11_000)):
        clock[0] += 10
        proc.gpu(10, 5, xe(busy, total))
        sample = sampler.sample()
        assert sample is not None
        use.append(sample["gpu"])
    # The first reading of a client has no interval to compare its boot-time total with.
    assert use == [0.0, 25.0]


@pytest.mark.skipif(sys.platform != "linux", reason="needs procfs")
def test_sampler_reads_the_real_procfs() -> None:
    sampler = ResourceSampler()
    sampler.sample()
    until = time.process_time() + 0.2
    while time.process_time() < until:
        pass
    sample = sampler.sample()
    assert sample is not None
    assert 0 < sample["keystoneCpu"] <= 100
    assert 0 < sample["keystoneMemory"] < sample["memoryTotal"]
    assert 0 < sample["memory"] < sample["memoryTotal"]


async def test_monitor_saves_minute_averages_for_the_api(tmp_path: Path) -> None:
    samples = iter([None, SAMPLE, {**SAMPLE, "cpu": 60.0, "gpu": None}, {**SAMPLE, "cpu": 90.0}, SAMPLE])

    class Sampler:
        def sample(self):
            return next(samples)

    now = int(time.time() * 1000)
    minute = now - now % MINUTE_MS - 5 * MINUTE_MS
    with closing(HistoryStore(tmp_path / "history.sqlite")) as store:
        monitor = ResourceMonitor(store, Sampler())
        for offset in (0, 10_000, 20_000, MINUTE_MS, 2 * MINUTE_MS):
            monitor.tick(minute + offset)
        assert monitor.status() == {"supported": False, **SAMPLE}

        async with TestClient(TestServer(create_status_app(lambda: {}, history=store))) as client:
            response = await client.get("/api/resources", params={"range": "1h"})
            assert response.status == 200
            page = await response.json()
            assert (await client.get("/api/resources", params={"range": "30d"})).status == 400
    assert [(point["time"], point["cpu"], point["gpu"]) for point in page["points"]] == [
        (minute, 50.0, 30.0),
        (minute + MINUTE_MS, 90.0, 30.0),
    ]
    assert page["bucketMs"] == MINUTE_MS
    assert (page["average"]["cpu"], page["peak"]["cpu"]) == (70.0, 90.0)
    assert page["peak"]["keystoneMemory"] == 200


def test_history_keeps_seven_days(tmp_path: Path) -> None:
    now = int(time.time() * 1000)
    row = dict.fromkeys(("cpu", "keystone_cpu", "memory", "memory_total", "keystone_memory", "gpu"), 1.0)
    path = tmp_path / "history.sqlite"
    with closing(HistoryStore(path)) as store:
        store.record_resources(now - RESOURCE_RETENTION_MS - MINUTE_MS, row)
        store.record_resources(now - RESOURCE_RETENTION_MS + MINUTE_MS, row)
    with closing(HistoryStore(path)):
        pass
    with closing(sqlite3.connect(path)) as conn:
        assert conn.execute("SELECT COUNT(*) FROM resource_minute").fetchone() == (1,)


async def test_monitor_runs_until_stopped(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(resources.sys, "platform", "linux")
    with closing(HistoryStore(tmp_path / "history.sqlite")) as store:

        class Broken:
            def sample(self):
                raise OSError("no procfs")

        monitor = ResourceMonitor(store, Broken())
        monitor.start()
        assert monitor.status() == {"supported": True}
        await monitor.stop()
        assert monitor.status() == {"supported": False}
