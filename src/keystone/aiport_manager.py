"""AI Ports added and removed from the dashboard while Keystone runs.

They are saved apart from config.yaml (<state_dir>/aiports.json) and merged into
``aiport.extra_ports`` at startup, so the shared config rules (validation, identities, the
primary port's bind address) apply to them unchanged.
"""

from __future__ import annotations

import asyncio
import contextlib
import ipaddress
import logging
from collections.abc import Callable
from typing import Any

from .aiport import AiPortService, failed_port_summary
from .aiport_net import (
    AddressError,
    HostAddress,
    ManagedPort,
    ManagedPortStore,
    add_address,
    address_in_use,
    can_manage_addresses,
    host_addresses,
    remove_address,
    suggest_free_address,
)
from .config import AiPortIdentity, AiPortInstanceConfig, Config
from .discovery import DiscoveryService, DiscoveryTarget

LOG = logging.getLogger(__name__)


def discovery_target(port: AiPortService) -> DiscoveryTarget:
    return DiscoveryTarget(
        mac=port.mac,
        advertise_ip=port.advertise_ip,
        hostname=port.hostname,
        info_provider=port.get_discovery_info,
        adopted_provider=lambda: port.adopted,
    )


class ManagedAiPorts:
    """Loads, starts, adds and removes dashboard ports; the runtime owns the running list."""

    def __init__(
        self,
        config: Config,
        *,
        ports: Callable[[], list[AiPortService]],
        discovery: Callable[[], DiscoveryService | None],
        make_port: Callable[[AiPortIdentity], AiPortService],
    ) -> None:
        self.config = config
        self._ports = ports
        self._discovery = discovery
        self._make_port = make_port
        self._store = ManagedPortStore(config.state_dir)
        self._managed: dict[str, ManagedPort] = {}
        # Why a saved port isn't running; it stays listed so it can be removed.
        self._failed: dict[str, str] = {}
        self._lock = asyncio.Lock()
        self.can_manage_addresses = False

    def is_managed(self, hostname: str) -> bool:
        return hostname in self._managed

    # --- shared bookkeeping ----------------------------------------------------------------

    def _append_extra_port(self, hostname: str, advertise_ip: str) -> None:
        """Add a port to aiport.extra_ports, or raise ValueError if config validation rejects it."""
        ports = self.config.aiport.extra_ports
        ports.append(AiPortInstanceConfig(hostname=hostname, advertise_ip=advertise_ip))
        try:
            self.config.validate_aiport_ports()
        except ValueError:
            ports.pop()
            raise

    def _drop_extra_port(self, hostname: str) -> None:
        ports = self.config.aiport.extra_ports
        ports[:] = [port for port in ports if port.hostname != hostname]

    def _mark_failed(self, hostname: str, exc: BaseException) -> None:
        LOG.error("AI Port %s from the dashboard can't start: %s", hostname, exc)
        self._failed[hostname] = str(exc)
        self._drop_extra_port(hostname)

    async def _save(self) -> None:
        await asyncio.to_thread(self._store.save, list(self._managed.values()))

    # --- startup --------------------------------------------------------------------------

    async def load(self) -> None:
        """Merge saved ports into the config and re-add their addresses (lost on reboot).

        Runs before the runtime derives AI Port identities.
        """
        self.can_manage_addresses = can_manage_addresses()
        configured = {identity.hostname for identity in self.config.aiport_identities()}
        for managed in self._store.load():
            if managed.hostname in configured:
                LOG.error("Ignoring dashboard AI Port %s: config.yaml defines a port with that name", managed.hostname)
                continue
            self._managed[managed.hostname] = managed
            try:
                self._append_extra_port(managed.hostname, managed.advertise_ip)
                local = {addr.ip for addr in await host_addresses()}
                if managed.owns_address and self.can_manage_addresses and managed.advertise_ip not in local:
                    await add_address(managed)
            except (ValueError, AddressError) as exc:
                self._mark_failed(managed.hostname, exc)

    async def start(self) -> None:
        """Start saved ports; one that can't start is reported instead of stopping Keystone."""
        for identity in self.config.aiport_identities()[1:]:
            if not self.is_managed(identity.hostname):
                continue
            port = self._make_port(identity)
            try:
                await port.start()
            except Exception as exc:  # noqa: BLE001 - shown in the dashboard instead
                await port.stop()
                self._mark_failed(identity.hostname, exc)
                continue
            self._ports().append(port)

    # --- dashboard operations (web_ui.AiPortAdmin) ---------------------------------------

    def annotate(self, status: dict[str, Any]) -> None:
        """Mark dashboard ports in ``combined_status`` output and list the ones not running."""
        for summary in status["ports"]:
            summary["managed"] = self.is_managed(summary["hostname"])
        status["ports"].extend(
            failed_port_summary(hostname, self._managed[hostname].advertise_ip, error)
            for hostname, error in self._failed.items()
            if hostname in self._managed
        )

    def _primary_address(self, local: list[HostAddress]) -> HostAddress | None:
        primary_ip = self.config.effective_aiport_advertise_ip
        return next((addr for addr in local if addr.ip == primary_ip), None)

    async def suggest_aiport(self) -> dict[str, Any]:
        """A free address next to the primary port's, for the Add AI Port form."""
        local = await host_addresses()
        base = self._primary_address(local)
        if base is None or not self.can_manage_addresses:
            return {"advertiseIp": None}
        taken = {port.advertise_ip for port in self._ports()} | {p.advertise_ip for p in self._managed.values()}
        return {"advertiseIp": await suggest_free_address(base, taken, {addr.ip for addr in local})}

    async def _claim_address(self, hostname: str, advertise_ip: str) -> ManagedPort:
        """Use an address already on the host, or check it is free and add it."""
        local = await host_addresses()
        existing = next((addr for addr in local if addr.ip == advertise_ip), None)
        if existing is not None:
            return ManagedPort(hostname, advertise_ip, existing.prefix, existing.interface, owns_address=False)
        base = self._primary_address(local)
        if not self.can_manage_addresses or base is None:
            raise AddressError(
                f"Keystone can't add {advertise_ip} to this host by itself. Add the address to the host, then try again."
            )
        if ipaddress.IPv4Address(advertise_ip) not in base.network:
            raise AddressError(f"Pick an address in {base.network}, the primary AI Port's network")
        if await address_in_use(advertise_ip):
            raise AddressError(f"{advertise_ip} is already used by another device on your network")
        managed = ManagedPort(hostname, advertise_ip, base.prefix, base.interface)
        await add_address(managed)
        return managed

    async def add_aiport(self, hostname: str, advertise_ip: str) -> dict[str, Any]:
        """Add an AI Port and start it right away; Protect then offers it for adoption."""
        async with self._lock:
            running = self._ports()
            if not running:
                raise ValueError("The virtual AI Port is off (aiport.enabled: false)")
            hostname, advertise_ip = hostname.strip().lower(), advertise_ip.strip()
            self._append_extra_port(hostname, advertise_ip)
            managed: ManagedPort | None = None
            port: AiPortService | None = None
            try:
                managed = await self._claim_address(hostname, advertise_ip)
                # The config's bind rule now accounts for the new port: off the wildcard.
                await running[0].rebind(self.config.effective_aiport_bind_host)
                port = self._make_port(self.config.aiport_identities()[-1])
                await port.start()
            except BaseException:
                if port is not None:
                    await port.stop()
                if managed is not None and managed.owns_address:
                    with contextlib.suppress(AddressError):
                        await remove_address(managed)
                self._drop_extra_port(hostname)
                raise
            running.append(port)
            if (discovery := self._discovery()) is not None:
                discovery.add_target(discovery_target(port))
            self._managed[hostname] = managed
            self._failed.pop(hostname, None)
            await self._save()
            LOG.info("Added AI Port %s at %s from the dashboard", hostname, advertise_ip)
            return {"hostname": hostname, "advertiseIp": advertise_ip, "mac": port.mac}

    async def remove_aiport(self, hostname: str) -> None:
        """Stop and forget a dashboard-added AI Port; config.yaml ports are left alone."""
        async with self._lock:
            managed = self._managed.get(hostname)
            if managed is None:
                raise ValueError(f"{hostname} wasn't added from the dashboard; remove it from config.yaml")
            running = self._ports()
            port = next((p for p in running[1:] if p.hostname == hostname), None)
            if port is not None:
                if not await port.stop():
                    raise RuntimeError(f"{hostname} is still stopping its cameras; try again shortly")
                running.remove(port)
                if (discovery := self._discovery()) is not None:
                    discovery.remove_target(port.mac)
            if managed.owns_address and self.can_manage_addresses:
                try:
                    await remove_address(managed)
                except AddressError as exc:
                    LOG.warning("Could not remove %s from the host: %s", managed.advertise_ip, exc)
            self._drop_extra_port(hostname)
            del self._managed[hostname]
            self._failed.pop(hostname, None)
            await self._save()
            LOG.info("Removed AI Port %s from the dashboard", hostname)
