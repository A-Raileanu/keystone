"""Tests for adding and removing AI Ports from the dashboard (no shell commands needed)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from aiohttp.test_utils import TestClient, TestServer

from keystone import aiport_manager, aiport_net
from keystone import app as app_mod
from keystone.aiport_net import AddressError, HostAddress, ManagedPort, ManagedPortStore
from keystone.app import KeystoneRuntime
from keystone.config import AiPortInstanceConfig, Config
from keystone.web_admin import SESSION_COOKIE, DashboardAdmin
from keystone.web_ui import CHANGE_HEADER, create_status_app

PRIMARY = HostAddress(ip="192.0.2.60", prefix=24, interface="eth0")


# --- aiport_net -------------------------------------------------------------------------


async def test_host_addresses_and_neighbour_probe_parse_ip_json(monkeypatch: pytest.MonkeyPatch):
    async def fake_ip(*args: str) -> str:
        if args[:3] == ("-j", "-4", "addr"):
            return json.dumps([
                {"ifname": "lo", "addr_info": [{"family": "inet", "local": "127.0.0.1", "prefixlen": 8, "scope": "host"}]},
                {"ifname": "eth0", "addr_info": [{"family": "inet", "local": "192.0.2.60", "prefixlen": 24, "scope": "global"}]},
            ])
        assert args == ("-j", "-4", "neigh", "show")
        return json.dumps([
            {"dst": "192.0.2.61", "lladdr": "02:00:00:00:00:01", "state": ["REACHABLE"]},
            {"dst": "192.0.2.62", "state": ["FAILED"]},
            {"dst": "192.0.2.70", "lladdr": "02:00:00:00:00:02", "state": ["STALE"]},
        ])

    monkeypatch.setattr(aiport_net, "_ip_binary", lambda: "/usr/sbin/ip")
    monkeypatch.setattr(aiport_net, "_run_ip", fake_ip)
    monkeypatch.setattr(aiport_net, "_PROBE_WAIT_S", 0)

    assert await aiport_net.host_addresses() == [PRIMARY]
    assert await aiport_net.address_in_use("192.0.2.61") is True
    assert await aiport_net.address_in_use("192.0.2.62") is False
    assert await aiport_net.addresses_in_use(["192.0.2.61", "192.0.2.62", "192.0.2.70"]) == {"192.0.2.61", "192.0.2.70"}
    # .61 answers ARP, .62 is taken by a port and .63 is on this host, so the next free one is .64.
    assert await aiport_net.suggest_free_address(PRIMARY, taken={"192.0.2.62"}, local={"192.0.2.63"}) == "192.0.2.64"


def test_can_manage_addresses_needs_linux_and_cap_net_admin(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    monkeypatch.setattr(aiport_net.sys, "platform", "darwin")
    assert aiport_net.can_manage_addresses() is False


def test_managed_port_store_round_trips_and_ignores_bad_entries(tmp_path: Path):
    store = ManagedPortStore(tmp_path)
    assert store.load() == []
    port = ManagedPort("keystone-aiport-2", "192.0.2.61", 24, "eth0")
    store.save([port])
    assert store.load() == [port]
    assert oct(store.path.stat().st_mode & 0o777) == "0o600"
    store.path.write_text(json.dumps({"ports": [{"hostname": "x"}, port.__dict__]}), encoding="utf-8")
    assert store.load() == [port]


# --- web_admin + endpoints ----------------------------------------------------------------


async def test_dashboard_password_is_set_once_then_required(tmp_path: Path):
    admin = DashboardAdmin(tmp_path)
    assert not admin.configured
    with pytest.raises(ValueError, match="at least 8"):
        await admin.set_initial_password("short")
    token = await admin.set_initial_password("correct horse")
    assert admin.configured and admin.session_valid(token)
    with pytest.raises(ValueError, match="already set"):
        await admin.set_initial_password("another one")
    assert await admin.login("192.0.2.5", "wrong password") == (None, 0.0)
    login_token, _ = await admin.login("192.0.2.5", "correct horse")
    assert admin.session_valid(login_token)
    admin.logout(login_token)
    assert not admin.session_valid(login_token)


class _FakeAiPortAdmin:
    def __init__(self) -> None:
        self.added: list[tuple[str, str]] = []

    async def suggest_aiport(self) -> dict[str, Any]:
        return {"advertiseIp": "192.0.2.61"}

    async def add_aiport(self, hostname: str, advertise_ip: str) -> dict[str, Any]:
        if advertise_ip == "192.0.2.99":
            raise AddressError("192.0.2.99 is already used by another device on your network")
        self.added.append((hostname, advertise_ip))
        return {"hostname": hostname, "advertiseIp": advertise_ip, "mac": "021122334455"}

    async def remove_aiport(self, hostname: str) -> None:
        raise ValueError(f"{hostname} wasn't added from the dashboard; remove it from config.yaml")


async def test_change_endpoints_need_header_same_origin_and_session(tmp_path: Path):
    fake = _FakeAiPortAdmin()
    app = create_status_app(
        lambda: {}, lambda: [], admin=DashboardAdmin(tmp_path), aiport_admin=fake
    )
    ok = {CHANGE_HEADER: "1"}
    async with TestClient(TestServer(app, host="127.0.0.1")) as client:
        assert await (await client.get("/api/admin")).json() == {"configured": False, "authenticated": False}

        # Changes are refused without the header, from another origin, and without a session.
        assert (await client.post("/api/admin/setup", json={"password": "correct horse"})).status == 403
        cross = {**ok, "Origin": "http://evil.example"}
        assert (await client.post("/api/admin/setup", json={"password": "correct horse"}, headers=cross)).status == 403
        assert (await client.post("/api/aiports", json={}, headers=ok)).status == 401

        resp = await client.post("/api/admin/setup", json={"password": "correct horse"}, headers=ok)
        assert resp.status == 200
        cookie = resp.cookies[SESSION_COOKIE]
        assert cookie["httponly"] and cookie["samesite"] == "Strict"

        suggestion = await client.get("/api/aiports/suggest", headers=ok)
        assert (await suggestion.json())["advertiseIp"] == "192.0.2.61"
        added = await client.post("/api/aiports", json={"hostname": "p2", "advertiseIp": "192.0.2.61"}, headers=ok)
        assert added.status == 201 and fake.added == [("p2", "192.0.2.61")]
        taken = await client.post("/api/aiports", json={"hostname": "p3", "advertiseIp": "192.0.2.99"}, headers=ok)
        assert taken.status == 422 and "already used" in (await taken.json())["error"]
        refused = await client.delete("/api/aiports/keystone-aiport", headers=ok)
        assert refused.status == 422

        await client.post("/api/admin/logout", headers=ok)
        assert (await client.get("/api/aiports/suggest", headers=ok)).status == 401
        wrong = await client.post("/api/admin/login", json={"password": "nope"}, headers=ok)
        assert wrong.status == 401


# --- runtime --------------------------------------------------------------------------------


class _FakePort:
    """Stands in for AiPortService so the runtime's orchestration runs without sockets."""

    fail_start: set[str] = set()

    def __init__(self, config: Config, *, identity, **kwargs: Any) -> None:
        self.identity = identity
        self.kwargs = kwargs
        self.mac = f"02{abs(hash(identity.hostname)) % 10**10:010d}"
        self.started = False
        self.detector = self.audio_vad = self.audio_classifier = self.package_detector = object()
        self._protect_camera_names: dict[str, str] = {}
        self._protect_camera_display_names: dict[str, str] = {}
        self._protect_camera_ids_by_mac: dict[str, str] = {}

    hostname = property(lambda self: self.identity.hostname)
    advertise_ip = property(lambda self: self.identity.advertise_ip)
    bind_host = property(lambda self: self.identity.bind_host or "0.0.0.0")
    adopted = False
    recent_activity: list[Any] = []

    async def start(self) -> None:
        if self.hostname in self.fail_start:
            raise OSError(99, f"Cannot assign requested address {self.advertise_ip}")
        self.started = True

    async def stop(self) -> bool:
        self.started = False
        return True

    async def rebind(self, bind_host: str) -> None:
        import dataclasses

        self.identity = dataclasses.replace(self.identity, bind_host=bind_host)

    async def wait_for_detection_idle(self) -> None:
        return None

    def get_discovery_info(self) -> dict[str, Any]:
        return {}

    def status(self) -> dict[str, Any]:
        return {
            "enabled": True, "hostname": self.hostname, "advertiseIp": self.advertise_ip, "mac": self.mac,
            "adopted": False, "connected": True, "authenticated": True, "connections": 1, "lastError": None,
            "totalSmartEvents": 0, "totalAudioEvents": 0, "audioEventsByType": {}, "totalFaces": 0,
            "totalPlates": 0, "packageDetection": {"totalPackages": 0}, "pairedCameras": [],
            "animalVerification": {}, "motionCrops": {"scans": 0, "hits": 0, "clipAnimals": {}},
        }


@pytest.fixture
def network(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """A fake host: its addresses, devices answering ARP, and whether Keystone may add addresses."""
    state: dict[str, Any] = {"addresses": [PRIMARY], "in_use": {"192.0.2.99"}, "can_manage": True}

    async def host_addresses() -> list[HostAddress]:
        return list(state["addresses"])

    async def add_address(port: ManagedPort) -> None:
        state["addresses"].append(HostAddress(port.advertise_ip, port.prefix, port.interface))

    async def remove_address(port: ManagedPort) -> None:
        state["addresses"] = [a for a in state["addresses"] if a.ip != port.advertise_ip]

    async def address_in_use(ip: str) -> bool:
        return ip in state["in_use"]

    async def addresses_in_use(ips: list[str]) -> set[str]:
        return set(ips) & state["in_use"]

    for name, fake in {
        "host_addresses": host_addresses,
        "add_address": add_address,
        "remove_address": remove_address,
        "address_in_use": address_in_use,
        "can_manage_addresses": lambda: state["can_manage"],
    }.items():
        monkeypatch.setattr(aiport_manager, name, fake)
    monkeypatch.setattr(aiport_net, "addresses_in_use", addresses_in_use)  # used by suggest_free_address
    monkeypatch.setattr(app_mod, "AiPortService", _FakePort)
    _FakePort.fail_start = set()

    class _FakeDiscovery:
        def __init__(self, *, targets, **_kw: Any) -> None:
            state["targets"] = list(targets)

        async def start(self) -> None: ...
        async def stop(self) -> None: ...
        def status(self) -> dict[str, int]:
            return {}

        def add_target(self, target) -> None:
            state["targets"].append(target)

        def remove_target(self, mac: str) -> None:
            state["targets"] = [t for t in state["targets"] if t.mac != mac]

    monkeypatch.setattr(app_mod, "DiscoveryService", _FakeDiscovery)
    return state


def _config(tmp_path: Path) -> Config:
    cfg = Config(state_dir=tmp_path / "state")
    cfg.controller.host = "192.0.2.10"
    cfg.controller.control_fingerprint = "0" * 64
    cfg.device.enabled = False
    cfg.device.advertise_ip = "192.0.2.60"
    cfg.device.discovery_enabled = True
    cfg.aiport.enabled = True
    cfg.web.enabled = False
    return cfg.resolve_defaults()


async def test_add_port_adds_address_rebinds_primary_and_persists(tmp_path: Path, network: dict[str, Any]):
    runtime = KeystoneRuntime(_config(tmp_path))
    await runtime.start()
    try:
        primary = runtime.aiports[0]
        assert primary.bind_host == "0.0.0.0"
        assert await runtime.managed_aiports.suggest_aiport() == {"advertiseIp": "192.0.2.61"}

        result = await runtime.managed_aiports.add_aiport("Keystone-AIPort-2", "192.0.2.61")
        assert result["hostname"] == "keystone-aiport-2"
        port = runtime.aiports[1]
        assert port.started and port.advertise_ip == "192.0.2.61"
        assert port.kwargs["detector"] is primary.detector  # shares the primary's models
        assert primary.bind_host == "192.0.2.60"  # moved off the wildcard so :443 is free on .61
        assert (await runtime.managed_aiports.suggest_aiport())["advertiseIp"] == "192.0.2.62"
        assert [a.ip for a in network["addresses"]] == ["192.0.2.60", "192.0.2.61"]
        assert [t.hostname for t in network["targets"]] == ["keystone-aiport", "keystone-aiport-2"]
        ports = runtime.get_status()["aiport"]["ports"]
        assert [(p["hostname"], p["managed"]) for p in ports] == [("keystone-aiport", False), ("keystone-aiport-2", True)]
        saved = json.loads((runtime.config.state_dir / "aiports.json").read_text())
        assert saved["ports"][0]["advertise_ip"] == "192.0.2.61"

        with pytest.raises(AddressError, match="already used by another device"):
            await runtime.managed_aiports.add_aiport("keystone-aiport-3", "192.0.2.99")
        with pytest.raises(AddressError, match="primary AI Port's network"):
            await runtime.managed_aiports.add_aiport("keystone-aiport-3", "198.51.100.5")
        with pytest.raises(ValueError, match="already used by another AI Port"):
            await runtime.managed_aiports.add_aiport("keystone-aiport-3", "192.0.2.61")
        assert [p.hostname for p in runtime.config.aiport.extra_ports] == ["keystone-aiport-2"]
        with pytest.raises(ValueError, match="config.yaml"):
            await runtime.managed_aiports.remove_aiport("keystone-aiport")

        await runtime.managed_aiports.remove_aiport("keystone-aiport-2")
        assert len(runtime.aiports) == 1 and not port.started
        assert [a.ip for a in network["addresses"]] == ["192.0.2.60"]
        assert [t.hostname for t in network["targets"]] == ["keystone-aiport"]
        assert json.loads((runtime.config.state_dir / "aiports.json").read_text()) == {"ports": []}
    finally:
        await runtime.stop()


async def test_without_cap_net_admin_only_existing_host_addresses_work(tmp_path: Path, network: dict[str, Any]):
    network["can_manage"] = False
    network["addresses"].append(HostAddress("192.0.2.70", 24, "eth0"))
    runtime = KeystoneRuntime(_config(tmp_path))
    await runtime.start()
    try:
        with pytest.raises(AddressError, match="can't add 192.0.2.61 to this host by itself"):
            await runtime.managed_aiports.add_aiport("keystone-aiport-2", "192.0.2.61")
        await runtime.managed_aiports.add_aiport("keystone-aiport-2", "192.0.2.70")
        await runtime.managed_aiports.remove_aiport("keystone-aiport-2")
        # The address was already there, so Keystone leaves it alone.
        assert "192.0.2.70" in [a.ip for a in network["addresses"]]
    finally:
        await runtime.stop()


async def test_restart_restores_ports_and_survives_one_that_cannot_start(tmp_path: Path, network: dict[str, Any]):
    cfg = _config(tmp_path)
    ManagedPortStore(cfg.state_dir).save([
        ManagedPort("keystone-aiport-2", "192.0.2.61", 24, "eth0"),
        ManagedPort("keystone-aiport-3", "192.0.2.62", 24, "eth0"),
    ])
    _FakePort.fail_start = {"keystone-aiport-3"}
    runtime = KeystoneRuntime(cfg)
    await runtime.start()
    try:
        # Addresses don't survive a container reboot, so start re-adds them.
        assert {a.ip for a in network["addresses"]} == {"192.0.2.60", "192.0.2.61", "192.0.2.62"}
        assert [p.hostname for p in runtime.aiports] == ["keystone-aiport", "keystone-aiport-2"]
        assert runtime.aiports[0].bind_host == "192.0.2.60"
        ports = {p["hostname"]: p for p in runtime.get_status()["aiport"]["ports"]}
        assert "Cannot assign requested address" in ports["keystone-aiport-3"]["lastError"]
        await runtime.managed_aiports.remove_aiport("keystone-aiport-3")
        assert [p.hostname for p in runtime.config.aiport.extra_ports] == ["keystone-aiport-2"]
    finally:
        await runtime.stop()


async def test_dashboard_port_named_like_a_config_port_is_ignored(tmp_path: Path, network: dict[str, Any]):
    cfg = _config(tmp_path)
    cfg.aiport.extra_ports = [AiPortInstanceConfig(hostname="keystone-aiport-2", advertise_ip="192.0.2.61")]
    ManagedPortStore(cfg.state_dir).save([ManagedPort("keystone-aiport-2", "192.0.2.65", 24, "eth0")])
    runtime = KeystoneRuntime(cfg)
    await runtime.start()
    try:
        assert [p.advertise_ip for p in runtime.aiports] == ["192.0.2.60", "192.0.2.61"]
        assert not runtime.get_status()["aiport"]["ports"][1]["managed"]
    finally:
        await runtime.stop()
