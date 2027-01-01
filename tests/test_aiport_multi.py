"""Tests for running several virtual AI Ports (aiport.extra_ports) from one install."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import yaml
from cryptography import x509

from keystone import aiport as aiport_mod
from keystone import app as app_mod
from keystone.aiport import combined_status
from keystone.app import KeystoneRuntime
from keystone.config import AiPortInstanceConfig, Config, load_config


class _DummyDetector:
    active_provider = "CPUExecutionProvider"

    async def prepare(self) -> None:
        return None


def _write_config(tmp_path: Path, aiport: dict[str, Any]) -> Path:
    path = tmp_path / "config.yaml"
    path.write_text(
        yaml.safe_dump(
            {
                "state_dir": str(tmp_path / "state"),
                "controller": {"host": "192.0.2.10"},
                "device": {"enabled": False, "advertise_ip": "192.0.2.50"},
                "aiport": {"enabled": True, **aiport},
            }
        ),
        encoding="utf-8",
    )
    return path


def test_extra_ports_load_from_yaml_and_resolve_identities(tmp_path: Path):
    path = _write_config(
        tmp_path,
        {
            "advertise_ip": "192.0.2.60",
            "extra_ports": [
                {"hostname": "Keystone-AIPort-2", "advertise_ip": "192.0.2.61"},
                {
                    "hostname": "keystone-aiport-3",
                    "advertise_ip": "192.0.2.62",
                    "bind_host": "192.0.2.62",
                    "mac": "02-11-22-33-44-55",
                },
            ],
        },
    )
    cfg = load_config(path, use_env=False)

    primary, second, third = cfg.aiport_identities()
    assert primary.primary and primary.state_subdir == "aiport"
    # device.bind_host defaults to 0.0.0.0; with extra ports the primary binds its own IP instead,
    # and every reader of the primary's bind address (launchd socket, doctor) sees the same value.
    assert primary.bind_host == cfg.effective_aiport_bind_host == "192.0.2.60"
    assert (second.hostname, second.advertise_ip, second.bind_host) == (
        "keystone-aiport-2",
        "192.0.2.61",
        "192.0.2.61",
    )
    assert second.state_subdir == "aiports/keystone-aiport-2"
    assert not second.primary
    assert third.mac == "021122334455"


def test_single_port_keeps_wildcard_bind(tmp_path: Path):
    cfg = load_config(_write_config(tmp_path, {"advertise_ip": "192.0.2.60"}), use_env=False)
    [primary] = cfg.aiport_identities()
    assert primary.bind_host == "0.0.0.0"


@pytest.mark.parametrize(
    ("extra_ports", "message"),
    [
        ([{"hostname": "port 2", "advertise_ip": "192.0.2.61"}], "lowercase letters"),
        ([{"hostname": "keystone-aiport", "advertise_ip": "192.0.2.61"}], "already used"),
        ([{"hostname": "p2", "advertise_ip": ""}], "dedicated IPv4"),
        ([{"hostname": "p2", "advertise_ip": "192.0.2.60"}], "192.0.2.60 is already used"),
        (
            [
                {"hostname": "p2", "advertise_ip": "192.0.2.61"},
                {"hostname": "p3", "advertise_ip": "192.0.2.61"},
            ],
            "already used",
        ),
        ([{"hostname": "p2", "advertise_ip": "192.0.2.61", "bind_host": "0.0.0.0"}], "specific address"),
        ([{"hostname": "p2", "advertise_ip": "192.0.2.61", "ip": "x"}], "unknown key 'ip'"),
        (["p2"], "must be a mapping"),
    ],
)
def test_extra_ports_validation(tmp_path: Path, extra_ports: list[Any], message: str):
    path = _write_config(tmp_path, {"advertise_ip": "192.0.2.60", "extra_ports": extra_ports})
    with pytest.raises(ValueError, match=message):
        load_config(path, use_env=False)


def test_extra_ports_reject_duplicate_mac(tmp_path: Path):
    cfg = Config(state_dir=tmp_path / "state")
    cfg.controller.host = "192.0.2.10"
    cfg.device.advertise_ip = "192.0.2.50"
    cfg.aiport.mac = "02:00:00:00:00:01"
    cfg.aiport.extra_ports = [
        AiPortInstanceConfig(hostname="p2", advertise_ip="192.0.2.61", mac="02:00:00:00:00:01")
    ]
    with pytest.raises(ValueError, match="mac 020000000001 is already used"):
        cfg.resolve_defaults()


class _FakePort:
    def __init__(
        self, hostname: str, *, adopted: bool, error: str | None, cameras: list[str], crop_scans: int = 0
    ):
        self._status = {
            "enabled": True,
            "hostname": hostname,
            "advertiseIp": f"ip-{hostname}",
            "mac": f"mac-{hostname}",
            "model": "UP AI PORT X",
            "adopted": adopted,
            "connected": True,
            "authenticated": True,
            "connections": 1,
            "lastError": error,
            "totalSmartEvents": 2,
            "totalAudioEvents": 1,
            "audioEventsByType": {"alrmBark": 1},
            "totalFaces": 0,
            "totalPlates": 3,
            "animalVerification": {"enabled": True, "promptsReady": crop_scans > 0, "checked": crop_scans},
            "motionCrops": {
                "limit": 2,
                "types": ["animal"],
                "scans": crop_scans,
                "hits": 1,
                "clipAnimals": {"enabled": True, "promptsReady": crop_scans > 0, "checked": crop_scans},
            },
            # The package model is shared, so every port reports the same scan count.
            "packageDetection": {"enabled": True, "scansRun": 7, "totalPackages": 1},
            "pairedCameras": [{"deviceId": cam} for cam in cameras],
        }

    def status(self) -> dict[str, Any]:
        return self._status


def test_combined_status_sums_counters_and_tags_cameras_by_port():
    merged = combined_status(
        [
            _FakePort("port-a", adopted=True, error=None, cameras=["CAM1", "CAM2"]),
            _FakePort("port-b", adopted=False, error="offline", cameras=["CAM3"], crop_scans=5),
        ]  # type: ignore[list-item]
    )
    assert merged["hostname"] == "port-a"
    assert merged["adopted"] is False
    assert merged["lastError"] == "port-b: offline"
    assert merged["connections"] == 2
    assert merged["totalSmartEvents"] == 4
    assert merged["totalPlates"] == 6
    assert merged["audioEventsByType"] == {"alrmBark": 2}
    assert merged["animalVerification"] == {"enabled": True, "promptsReady": True, "checked": 5}
    assert merged["motionCrops"] == {
        "limit": 2,  # a setting, not a counter
        "types": ["animal"],
        "scans": 5,
        "hits": 2,
        "clipAnimals": {"enabled": True, "promptsReady": True, "checked": 5},
    }
    assert merged["packageDetection"] == {"enabled": True, "scansRun": 7, "totalPackages": 2}
    assert [(cam["deviceId"], cam["aiport"]) for cam in merged["pairedCameras"]] == [
        ("CAM1", "port-a"),
        ("CAM2", "port-a"),
        ("CAM3", "port-b"),
    ]
    assert [(p["hostname"], p["pairedCameras"], p["adopted"]) for p in merged["ports"]] == [
        ("port-a", 2, True),
        ("port-b", 1, False),
    ]


async def test_runtime_runs_each_port_with_own_identity_and_shared_models(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    cfg = Config(state_dir=tmp_path / "state")
    cfg.controller.host = "192.0.2.10"
    cfg.controller.control_fingerprint = "0" * 64
    cfg.device.enabled = False
    cfg.device.advertise_ip = "192.0.2.50"
    cfg.device.discovery_enabled = True
    cfg.aiport.enabled = True
    cfg.aiport.bind_host = "127.0.0.1"
    cfg.aiport.advertise_ip = "192.0.2.60"
    cfg.aiport.mgmt_port = 0
    cfg.aiport.extra_ports = [
        AiPortInstanceConfig(hostname="keystone-aiport-2", advertise_ip="192.0.2.61", bind_host="127.0.0.1")
    ]
    cfg.web.enabled = False

    detectors: list[_DummyDetector] = []

    def _detector(**_kw: Any) -> _DummyDetector:
        detectors.append(_DummyDetector())
        return detectors[-1]

    monkeypatch.setattr(aiport_mod, "YoloxDetector", _detector)

    captured_targets: list[Any] = []

    class _FakeDiscovery:
        def __init__(self, *, port: int, targets, unicast_controller_host: str = "", unicast_controller_port: int = 0):
            captured_targets.extend(targets)

        def status(self) -> dict[str, int]:
            return {}

        async def start(self) -> None:
            return None

        async def stop(self) -> None:
            return None

    monkeypatch.setattr(app_mod, "DiscoveryService", _FakeDiscovery)

    runtime = KeystoneRuntime(cfg.resolve_defaults())
    await runtime.start()
    try:
        primary, extra = runtime.aiports
        assert runtime.aiport is primary
        assert len(detectors) == 1
        assert extra.detector is primary.detector
        assert extra.audio_vad is primary.audio_vad
        assert extra.package_detector is primary.package_detector
        assert extra._protect_camera_names is primary._protect_camera_names
        assert extra._protect_camera_display_names is primary._protect_camera_display_names
        assert extra._protect_camera_ids_by_mac is primary._protect_camera_ids_by_mac

        assert primary.mac != extra.mac
        assert primary.device_id != extra.device_id
        extra_dir = cfg.state_dir / "aiports" / "keystone-aiport-2"
        assert (extra_dir / "device-state.json").is_file()
        cert = x509.load_pem_x509_certificate((extra_dir / "device.crt").read_bytes())
        san = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
        assert [str(ip) for ip in san.get_values_for_type(x509.IPAddress)] == ["192.0.2.61"]
        _, headers = extra._ws_url_and_headers()
        assert headers["camera-ip"] == "192.0.2.61"
        assert headers["camera-mac"] == extra.mac

        assert [(t.hostname, t.advertise_ip, t.mac) for t in captured_targets] == [
            ("keystone-aiport", "192.0.2.60", primary.mac),
            ("keystone-aiport-2", "192.0.2.61", extra.mac),
        ]
        assert [t.adopted_provider() for t in captured_targets] == [False, False]

        status = runtime.get_status()["aiport"]
        assert [p["hostname"] for p in status["ports"]] == ["keystone-aiport", "keystone-aiport-2"]
        assert status["mac"] == primary.mac
    finally:
        await runtime.stop()
    assert runtime.aiports == []
    assert runtime.aiport is None


async def test_rebind_moves_the_management_listener(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    cfg = Config(state_dir=tmp_path / "state")
    cfg.controller.host = "192.0.2.10"
    cfg.device.enabled = False
    cfg.device.advertise_ip = "127.0.0.1"
    cfg.aiport.enabled = True
    cfg.aiport.mgmt_port = 0
    cfg.aiport.mgmt_use_tls = False
    monkeypatch.setattr(aiport_mod, "YoloxDetector", lambda **_kw: _DummyDetector())
    port = aiport_mod.AiPortService(cfg.resolve_defaults(), expected_fingerprint="0" * 64)
    await port.start()
    try:
        assert port.bind_host == "0.0.0.0"
        assert {addr[0] for addr in port._mgmt_runner.addresses} == {"0.0.0.0"}
        await port.rebind("127.0.0.1")
        assert port.bind_host == "127.0.0.1"
        assert {addr[0] for addr in port._mgmt_runner.addresses} == {"127.0.0.1"}
    finally:
        await port.stop()
