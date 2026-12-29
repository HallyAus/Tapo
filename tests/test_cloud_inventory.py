"""Offline checks for the merged Kasa and Tapo inventory."""

from unittest.mock import AsyncMock, MagicMock

import pytest
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.update_coordinator import UpdateFailed

from custom_components.tapo_cloud.api import (
    TPLinkAuthError,
    TPLinkCloudBridge,
    TPLinkCloudError,
)
from custom_components.tapo_cloud.coordinator import TapoCloudCoordinator


async def _poll(kasa, tapo):
    """Drive a coordinator refresh through the real merge with no network I/O."""
    coordinator = MagicMock()
    coordinator.entry.options = {"local_probe": False}
    bridge = coordinator.bridge
    bridge._async_call = AsyncMock(side_effect=[kasa, tapo])
    bridge.async_get_devices = TPLinkCloudBridge.async_get_devices.__get__(bridge)
    return await TapoCloudCoordinator._async_update_data(coordinator)


@pytest.mark.asyncio
async def test_both_clouds_unreachable():
    """An outage must not replace the inventory with a successful empty poll."""
    with pytest.raises(UpdateFailed, match="Both cloud device lists failed"):
        await _poll(TPLinkCloudError("temporary"), TPLinkCloudError("temporary"))


@pytest.mark.asyncio
async def test_empty_inventory():
    """Two successful empty responses are a valid result."""
    assert await _poll([], []) == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("working", ["kasa", "tapo"])
async def test_partial_inventory(working):
    """A single working cloud can still provide devices."""
    devices = [{"deviceId": "fixture", "status": 0}]
    failure = TPLinkCloudError("temporary")
    result = (
        await _poll(devices, failure)
        if working == "kasa"
        else await _poll(failure, devices)
    )
    assert result["fixture"].info["cloud_type"] == working


@pytest.mark.asyncio
async def test_rejected_login():
    """A rejected login must still trigger reauthentication."""
    with pytest.raises(ConfigEntryAuthFailed):
        await _poll(TPLinkAuthError("rejected"), [])
