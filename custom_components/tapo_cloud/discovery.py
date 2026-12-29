"""Local UDP discovery probe.

Broadcasts the two TP-Link discovery queries on the local network and
records which local protocol each device answers with. This lets the
integration flag devices that are TPAP-locked (cloud-only) versus ones
that still speak KLAP/AES/legacy-IOT and could use the core `tplink`
integration for local control.

Wire formats match python-kasa's Discover implementation:
- Port 9999: XOR-scrambled JSON {"system":{"get_sysinfo":{}}} (legacy IOT)
- Ports 20002/20004: fixed 16-byte magic query; reply is a 16-byte header
  followed by cleartext JSON that includes mgt_encrypt_schm.encrypt_type
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from contextlib import ExitStack
from dataclasses import dataclass
from ipaddress import IPv4Address, IPv4Interface, IPv4Network

from homeassistant.components import network
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError

_LOGGER = logging.getLogger(__name__)

LEGACY_PORT = 9999
NEW_PORTS = (20002, 20004)
NEW_QUERY = bytes.fromhex("020000010000000000000000463cb5d3")
LEGACY_QUERY = b'{"system":{"get_sysinfo":{}}}'
MAX_REPLY_BYTES = 16 * 1024
MAX_REPLIES_PER_INTERFACE = 512
# Permit only directly attached private and link-local LANs.
_LAN_RANGES = tuple(
    IPv4Network(cidr)
    for cidr in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "169.254.0.0/16")
)

# Local protocols python-kasa can handle today (TPAP notably absent).
LOCALLY_SUPPORTED = {"iot", "klap", "aes"}


@dataclass
class LocalInfo:
    """What a device answered on the local network."""

    ip: str
    protocol: str  # "iot", "klap", "aes", "tpap", or lowercase encrypt_type


def _xor_encrypt(plain: bytes) -> bytes:
    key = 171
    out = bytearray()
    for byte in plain:
        key ^= byte
        out.append(key)
    return bytes(out)


def _xor_decrypt(cipher: bytes) -> bytes:
    key = 171
    out = bytearray()
    for byte in cipher:
        out.append(key ^ byte)
        key = byte
    return bytes(out)


def normalize_mac(raw_mac: str | None) -> str | None:
    """Lowercase hex, no separators — for matching cloud and local records."""
    if not isinstance(raw_mac, str) or not re.fullmatch(
        r"[0-9a-fA-F]{2}([:-]?)(?:[0-9a-fA-F]{2}\1){4}[0-9a-fA-F]{2}", raw_mac
    ):
        return None
    return raw_mac.replace(":", "").replace("-", "").lower()


def _lan_interfaces(adapters: list[network.Adapter]) -> list[IPv4Interface]:
    """Select one enabled unicast source per directly attached LAN."""
    interfaces: dict[IPv4Network, IPv4Interface] = {}
    for adapter in adapters:
        if not isinstance(adapter, dict) or adapter.get("enabled") is not True:
            continue
        addresses = adapter.get("ipv4")
        if not isinstance(addresses, list):
            continue
        for config in addresses:
            if not isinstance(config, dict):
                continue
            address = config.get("address")
            prefix = config.get("network_prefix")
            if not isinstance(address, str) or type(prefix) is not int:
                continue
            try:
                interface = IPv4Interface((address, prefix))
            except ValueError:
                continue
            subnet = interface.network
            if interface.ip in (subnet.network_address, subnet.broadcast_address):
                continue  # Also excludes point-to-point /31 and host /32.
            if any(subnet.subnet_of(lan) for lan in _LAN_RANGES):
                interfaces.setdefault(subnet, interface)
    return list(interfaces.values())


class _ProbeProtocol(asyncio.DatagramProtocol):
    def __init__(self, results: dict[str, LocalInfo], interface: IPv4Interface) -> None:
        self._results = results
        self._interface = interface
        self._remaining = MAX_REPLIES_PER_INTERFACE

    def datagram_received(self, data: bytes, addr: tuple[str, int]) -> None:
        if not self._remaining or not data or len(data) > MAX_REPLY_BYTES:
            return
        ip, port = addr
        subnet = self._interface.network
        try:
            source = IPv4Address(ip)
            if source not in subnet or source in (
                self._interface.ip,
                subnet.network_address,
                subnet.broadcast_address,
            ):
                return
            self._remaining -= 1
            if port in NEW_PORTS and data.startswith(b"\x02\x00") and len(data) > 16:
                self._handle_new(data, ip)
            elif port == LEGACY_PORT:
                self._handle_legacy(data, ip)
        except (ValueError, RecursionError):
            _LOGGER.debug("Unparseable discovery reply from %s", ip)

    def _handle_new(self, data: bytes, ip: str) -> None:
        payload = json.loads(data[16:])
        if not isinstance(payload, dict):
            return
        result = payload.get("result", payload)
        if not isinstance(result, dict):
            return
        mac = normalize_mac(result.get("mac"))
        if not mac:
            return
        existing = self._results.get(mac)
        if existing and existing.protocol == "iot":
            return  # A legacy reply takes precedence.
        scheme = result.get("mgt_encrypt_schm", {})
        if not isinstance(scheme, dict):
            return
        encrypt_type = scheme.get("encrypt_type", result.get("encrypt_type"))
        if isinstance(encrypt_type, list):
            encrypt_type = encrypt_type[0] if encrypt_type else None
        if encrypt_type is None:
            encrypt_type = "unknown"
        if not isinstance(encrypt_type, str) or not re.fullmatch(
            r"[a-zA-Z0-9_-]{1,32}", encrypt_type
        ):
            return
        self._results[mac] = LocalInfo(ip=ip, protocol=encrypt_type.lower())

    def _handle_legacy(self, data: bytes, ip: str) -> None:
        payload = json.loads(_xor_decrypt(data))
        if not isinstance(payload, dict) or not isinstance(payload.get("system"), dict):
            return
        sysinfo = payload["system"].get("get_sysinfo")
        if not isinstance(sysinfo, dict):
            return
        mac = normalize_mac(sysinfo.get("mac") or sysinfo.get("mic_mac"))
        if mac:
            self._results[mac] = LocalInfo(ip=ip, protocol="iot")

    def error_received(self, exc: Exception) -> None:
        _LOGGER.debug("Discovery socket error: %s", exc)


async def async_probe_local(
    hass: HomeAssistant, timeout: float = 3.0
) -> dict[str, LocalInfo]:
    """Probe enabled LANs within one shared window. Never fall back to wildcard UDP."""
    results: dict[str, LocalInfo] = {}
    try:
        adapters = await network.async_get_adapters(hass)
    except (HomeAssistantError, OSError) as err:
        _LOGGER.debug("Cannot enumerate discovery interfaces: %s", err)
        return results

    loop = asyncio.get_running_loop()
    with ExitStack() as stack:
        sockets = []
        for interface in _lan_interfaces(adapters):
            try:
                transport, _ = await loop.create_datagram_endpoint(
                    lambda interface=interface: _ProbeProtocol(results, interface),
                    local_addr=(str(interface.ip), 0),
                    allow_broadcast=True,
                )
            except OSError as err:
                _LOGGER.debug("Cannot open discovery socket: %s", err)
                continue
            stack.callback(transport.close)
            sockets.append((transport, str(interface.network.broadcast_address)))

        if not sockets:
            _LOGGER.debug("No eligible IPv4 LAN available for discovery")
            return results

        legacy_query = _xor_encrypt(LEGACY_QUERY)
        for _ in range(2):
            for transport, broadcast in sockets:
                try:
                    transport.sendto(legacy_query, (broadcast, LEGACY_PORT))
                    for port in NEW_PORTS:
                        transport.sendto(NEW_QUERY, (broadcast, port))
                except OSError as err:
                    _LOGGER.debug("Discovery send failed: %s", err)
            await asyncio.sleep(timeout / 2)

    return results
