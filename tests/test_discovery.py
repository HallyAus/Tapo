"""Exercise local discovery entirely through fake adapters and UDP transports."""

import asyncio
import json
from ipaddress import IPv4Interface
from unittest.mock import AsyncMock, Mock, call

import pytest

from custom_components.tapo_cloud import discovery as d
from custom_components.tapo_cloud.coordinator import TapoCloudCoordinator


def adapter(address, prefix=24, enabled=True):
    return {
        "enabled": enabled,
        "ipv4": [{"address": address, "network_prefix": prefix}],
    }


@pytest.fixture
async def endpoints(monkeypatch):
    adapters = AsyncMock(return_value=[adapter("192.168.1.2"), adapter("10.0.2.3", 20)])
    endpoint = AsyncMock()
    monkeypatch.setattr(d.network, "async_get_adapters", adapters)
    monkeypatch.setattr(
        asyncio.get_running_loop(), "create_datagram_endpoint", endpoint
    )
    return adapters, endpoint


async def test_bind_and_broadcast_only_to_enabled_lans(endpoints):
    adapters, endpoint = endpoints
    adapters.return_value.append(adapter("192.168.1.5"))
    first, second = Mock(), Mock()
    endpoint.side_effect = [(first, None), (second, None)]
    hass = Mock()
    assert await d.async_probe_local(hass, timeout=0) == {}
    adapters.assert_awaited_once_with(hass)
    assert [item.kwargs for item in endpoint.await_args_list] == [
        {"local_addr": (ip, 0), "allow_broadcast": True}
        for ip in ("192.168.1.2", "10.0.2.3")
    ]
    for transport, broadcast in [(first, "192.168.1.255"), (second, "10.0.15.255")]:
        assert (
            transport.sendto.call_args_list
            == [
                call(d._xor_encrypt(d.LEGACY_QUERY), (broadcast, 9999)),
                call(d.NEW_QUERY, (broadcast, 20002)),
                call(d.NEW_QUERY, (broadcast, 20004)),
            ]
            * 2
        )
        transport.close.assert_called_once_with()


async def test_no_wildcard_fallback(endpoints):
    adapters, endpoint = endpoints
    adapters.return_value = [
        adapter("192.168.1.2", enabled=False),
        adapter("0.0.0.0", 0),
        adapter("127.0.0.1"),
        adapter("8.8.8.8"),
        adapter("192.168.1.1", 8),
        adapter("192.168.1.255"),
        adapter("10.0.0.0"),
        adapter("10.0.0.1", 31),
        adapter("10.0.0.1", 32),
        adapter("invalid"),
        adapter("10.0.0.1", 33),
        adapter("10.0.0.1", None),
        adapter("10.0.0.1", enabled=1),
        {"enabled": True, "ipv4": None},
        {"enabled": True, "ipv4": [None, {}]},
        adapter("::1"),
    ]
    assert await d.async_probe_local(Mock(), timeout=0) == {}
    adapters.side_effect = OSError
    assert await d.async_probe_local(Mock(), timeout=0) == {}
    endpoint.assert_not_awaited()


async def test_failed_interface_does_not_prevent_other_probe(endpoints):
    _, endpoint = endpoints
    transport = Mock()
    endpoint.side_effect = [OSError(), (transport, None)]
    assert await d.async_probe_local(Mock(), timeout=0) == {}
    assert transport.sendto.call_count == 6
    transport.close.assert_called_once_with()


async def test_cancel_during_setup_closes_open_socket(endpoints):
    _, endpoint = endpoints
    transport = Mock()
    endpoint.side_effect = [(transport, None), asyncio.CancelledError()]
    with pytest.raises(asyncio.CancelledError):
        await d.async_probe_local(Mock(), timeout=0)
    transport.close.assert_called_once_with()


def modern(payload):
    return d.NEW_QUERY + json.dumps(payload).encode()


def legacy(payload):
    return d._xor_encrypt(json.dumps(payload).encode())


MAC = "ab:cd:ef:01:23:45"
IP = "192.168.1.4"


def test_reply_formats_and_legacy_priority():
    results = {}
    probe = d._ProbeProtocol(results, IPv4Interface("192.168.1.2/24"))
    reply = modern(
        {"result": {"mac": MAC, "mgt_encrypt_schm": {"encrypt_type": "KLAP"}}}
    )
    probe.datagram_received(reply, (IP, 20002))
    assert results == {"abcdef012345": d.LocalInfo(IP, "klap")}
    probe.datagram_received(modern({"mac": MAC, "encrypt_type": ["TPAP"]}), (IP, 20004))
    assert results["abcdef012345"].protocol == "tpap"
    old = legacy({"system": {"get_sysinfo": {"mic_mac": "AB-CD-EF-01-23-45"}}})
    probe.datagram_received(old, (IP, 9999))
    probe.datagram_received(reply, (IP, 20002))
    assert results == {"abcdef012345": d.LocalInfo(IP, "iot")}


def test_reject_unrelated_malformed_and_excessive_replies(monkeypatch):
    results = {}
    probe = d._ProbeProtocol(results, IPv4Interface("192.168.1.2/24"))
    valid = modern({"mac": MAC})
    for source in (
        "192.168.1.0",
        "192.168.1.255",
        "192.168.1.2",
        "192.168.2.4",
        "invalid",
    ):
        probe.datagram_received(valid, (source, 20002))
    probe.datagram_received(valid, (IP, 54321))
    for data in [
        valid + b" " * d.MAX_REPLY_BYTES,
        modern([]),
        modern({"result": [1]}),
        modern({"mac": 42}),
        modern({"mac": "zzzzzzzzzzzz"}),
        modern({"mac": MAC, "mgt_encrypt_schm": [1]}),
        modern({"mac": MAC, "encrypt_type": [42]}),
        d.NEW_QUERY + b"[" * 4000,
    ]:
        probe.datagram_received(data, (IP, 20002))
    for data in [[], {"system": 1}, {"system": {"get_sysinfo": [1]}}]:
        probe.datagram_received(legacy(data), (IP, 9999))
    assert not results
    monkeypatch.setattr(d, "MAX_REPLIES_PER_INTERFACE", 1)
    probe = d._ProbeProtocol(results, IPv4Interface("192.168.1.2/24"))
    probe.datagram_received(valid, (IP, 20002))
    probe.datagram_received(valid, ("192.168.1.7", 20002))
    assert results == {"abcdef012345": d.LocalInfo(IP, "unknown")}


@pytest.mark.parametrize("during_state", [False, True])
async def test_cancel_coordinator_closes_active_probe(endpoints, during_state):
    adapters, endpoint = endpoints
    first, second = Mock(), Mock()
    endpoint.side_effect = [(first, None), (second, None)]
    sent = asyncio.Event()
    polling = asyncio.Event()
    second.sendto.side_effect = lambda *_: sent.set()

    async def pending(*args):
        polling.set()
        await asyncio.Event().wait()

    co = Mock()
    co.entry.options = {"local_probe": True}
    co.bridge.async_get_devices = AsyncMock(side_effect=pending)
    if during_state:
        co.bridge.async_get_devices = AsyncMock(
            return_value=[{"deviceId": "test", "status": 1}]
        )
        co.bridge.async_device_request = AsyncMock(side_effect=pending)
    task = asyncio.create_task(TapoCloudCoordinator._async_update_data(co))
    try:
        async with asyncio.timeout(2):
            await polling.wait()
            await sent.wait()
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    adapters.assert_awaited_once_with(co.hass)
    for transport in (first, second):
        transport.close.assert_called_once_with()
        assert transport.sendto.call_count == 3
