"""Tests for the cloud coordinator (Tapo #1)."""
from __future__ import annotations

import logging
from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components.tapo_cloud.api import TPLinkCloudError
from custom_components.tapo_cloud.coordinator import TapoCloudCoordinator


async def test_offline_device_skip_is_logged(caplog: pytest.LogCaptureFixture) -> None:
    """A device the cloud reports with status 0 is skipped with a DEBUG line."""
    bridge = MagicMock()
    bridge.async_get_devices = AsyncMock(
        return_value=[
            {"deviceId": "dev1", "alias": "Lounge", "deviceModel": "L510E", "status": 0}
        ]
    )
    bridge.async_device_request = AsyncMock()

    coordinator = MagicMock()
    coordinator.entry.options = {"local_probe": False}
    coordinator.bridge = bridge

    caplog.set_level(logging.DEBUG, logger="custom_components.tapo_cloud.coordinator")
    devices = await TapoCloudCoordinator._async_update_data(coordinator)

    assert not devices["dev1"].online
    bridge.async_device_request.assert_not_called()
    assert "Skipping Lounge (L510E): cloud reports status 0, not online" in caplog.text


async def test_energy_probe_recovers_without_reloading() -> None:
    """A transient first failure is retried without disabling the meter."""
    bridge = MagicMock()
    bridge.async_get_devices = AsyncMock(
        return_value=[{"deviceId": "meter", "deviceModel": "P110", "status": 1}]
    )
    sysinfo = {"system": {"get_sysinfo": {}}}
    reading = {"emeter": {"get_realtime": {"power_mw": 4500}}}
    bridge.async_device_request = AsyncMock(side_effect=[
        sysinfo, TPLinkCloudError("temporary"),
        sysinfo, None,
        sysinfo,  # backoff after two consecutive failures
        sysinfo, reading,
        sysinfo, TPLinkCloudError("temporary"),
        sysinfo, reading,
    ])
    coordinator = MagicMock()
    coordinator.entry.options = {"local_probe": False}
    coordinator.bridge = bridge
    coordinator._emeter_support = {}
    coordinator._emeter_failures = {}
    coordinator._emeter_skip_polls = {}
    coordinator._async_fetch_emeter = TapoCloudCoordinator._async_fetch_emeter.__get__(coordinator)

    async def poll():
        return (await TapoCloudCoordinator._async_update_data(coordinator))["meter"]

    for _ in range(3):
        assert (await poll()).emeter is None
    assert (await poll()).emeter == {"power": 4.5}
    missed = await poll()
    assert missed.emeter_supported and missed.emeter is None
    assert (await poll()).emeter == {"power": 4.5}
