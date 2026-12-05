"""LAN addresses for dashboard-managed AI Ports: probe, add and remove them on this host.

Protect adopts every AI Port on TCP 443 of its own IP, so each extra port needs a second
address on the host. With CAP_NET_ADMIN (Linux, granted by the installer's systemd unit)
Keystone adds those addresses itself through ``ip``; otherwise the dashboard falls back
to showing the command to run.
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import ipaddress
import json
import logging
import shutil
import socket
import sys
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from .control import write_private_json

LOG = logging.getLogger(__name__)

CAP_NET_ADMIN = 12
_PROBE_WAIT_S = 1.0
_SUGGEST_CANDIDATES = 32
_IN_USE_NEIGH_STATES = {"REACHABLE", "STALE", "DELAY", "PROBE", "PERMANENT", "NOARP"}


class AddressError(RuntimeError):
    """An address could not be probed, added or removed; the message is shown to the user."""


@dataclass(frozen=True)
class HostAddress:
    """An IPv4 address assigned to a local interface."""

    ip: str
    prefix: int
    interface: str

    @property
    def network(self) -> ipaddress.IPv4Network:
        return ipaddress.IPv4Interface(f"{self.ip}/{self.prefix}").network


@dataclass
class ManagedPort:
    """An AI Port added from the dashboard; persisted in <state_dir>/aiports.json."""

    hostname: str
    advertise_ip: str
    prefix: int
    interface: str
    # False when the address was already on the host (or Keystone can't manage addresses).
    owns_address: bool = True


@functools.cache
def _ip_binary() -> str | None:
    return shutil.which("ip") or next(
        (path for path in ("/usr/sbin/ip", "/sbin/ip") if Path(path).is_file()), None
    )


def can_manage_addresses() -> bool:
    """True when this process may add addresses itself (Linux, ``ip`` present, CAP_NET_ADMIN)."""
    if not sys.platform.startswith("linux") or _ip_binary() is None:
        return False
    try:
        for line in Path("/proc/self/status").read_text(encoding="ascii").splitlines():
            if line.startswith("CapEff:"):
                return bool(int(line.split()[1], 16) >> CAP_NET_ADMIN & 1)
    except (OSError, ValueError, IndexError):
        pass
    return False


async def _run_ip(*args: str) -> str:
    binary = _ip_binary()
    if binary is None:
        raise AddressError("The ip command (iproute2) is not installed")
    proc = await asyncio.create_subprocess_exec(
        binary, *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
    )
    out, err = await proc.communicate()
    if proc.returncode != 0:
        raise AddressError(err.decode("utf-8", "replace").strip() or f"ip {' '.join(args)} failed")
    return out.decode("utf-8", "replace")


async def host_addresses() -> list[HostAddress]:
    """Every global IPv4 address on this host (empty when ``ip`` is unavailable)."""
    if _ip_binary() is None:
        return []
    try:
        links = json.loads(await _run_ip("-j", "-4", "addr", "show"))
    except (AddressError, ValueError):
        return []
    return [
        HostAddress(ip=info["local"], prefix=int(info["prefixlen"]), interface=link["ifname"])
        for link in links
        for info in link.get("addr_info", [])
        if info.get("family") == "inet" and info.get("scope") == "global" and "local" in info
    ]


async def addresses_in_use(ips: list[str]) -> set[str]:
    """The ``ips`` another device answers ARP for (only meaningful on a local subnet).

    One datagram per address triggers ARP resolution for all of them, so a whole batch
    costs a single wait and a single neighbour-table read.
    """
    if not ips:
        return set()
    with contextlib.suppress(OSError), socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.setblocking(False)
        for ip in ips:
            with contextlib.suppress(OSError):
                sock.sendto(b"", (ip, 9))  # Discard port; the packet only triggers ARP.
    await asyncio.sleep(_PROBE_WAIT_S)
    try:
        neighbours = json.loads(await _run_ip("-j", "-4", "neigh", "show"))
    except (AddressError, ValueError):
        return set()
    wanted = set(ips)
    return {
        entry["dst"]
        for entry in neighbours
        if entry.get("dst") in wanted and entry.get("lladdr") and set(entry.get("state", [])) & _IN_USE_NEIGH_STATES
    }


async def address_in_use(ip: str) -> bool:
    return ip in await addresses_in_use([ip])


async def suggest_free_address(base: HostAddress, taken: set[str], local: set[str]) -> str | None:
    """First address after ``base`` in its subnet that no port or host uses and nothing answers on."""
    network = base.network
    start = int(ipaddress.IPv4Address(base.ip))
    candidates = []
    for offset in range(1, _SUGGEST_CANDIDATES + 1):
        candidate = ipaddress.IPv4Address(start + offset)
        if candidate not in network or candidate == network.broadcast_address:
            break
        if str(candidate) not in taken | local:
            candidates.append(str(candidate))
    in_use = await addresses_in_use(candidates)
    return next((ip for ip in candidates if ip not in in_use), None)


async def add_address(port: ManagedPort) -> None:
    """Assign the port's IP to its interface (callers check it isn't there yet)."""
    await _run_ip("addr", "add", f"{port.advertise_ip}/{port.prefix}", "dev", port.interface)
    LOG.info("Added %s/%d on %s for AI Port %s", port.advertise_ip, port.prefix, port.interface, port.hostname)


async def remove_address(port: ManagedPort) -> None:
    if not any(addr.ip == port.advertise_ip for addr in await host_addresses()):
        return
    await _run_ip("addr", "del", f"{port.advertise_ip}/{port.prefix}", "dev", port.interface)
    LOG.info("Removed %s from %s (AI Port %s)", port.advertise_ip, port.interface, port.hostname)


class ManagedPortStore:
    """Dashboard-added AI Ports, kept apart from config.yaml so user edits are never rewritten."""

    def __init__(self, state_dir: Path) -> None:
        self.path = state_dir / "aiports.json"

    def load(self) -> list[ManagedPort]:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return []
        except (OSError, ValueError) as exc:
            LOG.error("Ignoring unreadable %s (%s)", self.path, exc)
            return []
        ports: list[ManagedPort] = []
        for entry in raw.get("ports", []) if isinstance(raw, dict) else []:
            try:
                ports.append(ManagedPort(**entry))
            except TypeError:
                LOG.error("Ignoring malformed AI Port entry in %s: %r", self.path, entry)
        return ports

    def save(self, ports: list[ManagedPort]) -> None:
        payload: dict[str, Any] = {"ports": [asdict(port) for port in ports]}
        write_private_json(self.path, payload)
