"""Cloud inventory, rotation and diagnostics regression tests."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.update_coordinator import UpdateFailed

from custom_components import tapo_cloud
from custom_components.tapo_cloud.api import (
    TPLinkAuthError,
    TPLinkCloudBridge,
    TPLinkCloudError,
    TPLinkMFARequiredError,
    _thing_result,
)
from custom_components.tapo_cloud.const import DOMAIN
from custom_components.tapo_cloud.coordinator import TapoCloudCoordinator
from custom_components.tapo_cloud.diagnostics import async_get_config_entry_diagnostics


@pytest.fixture
def bridge():
    client = TPLinkCloudBridge(None, None, "user", "password", "terminal")
    for cloud in (client.kasa, client.tapo):
        cloud.token = "fixture"
        cloud.async_get_device_list = AsyncMock(return_value=[])
    return client


@pytest.mark.parametrize("failure", [TPLinkAuthError, TPLinkMFARequiredError])
async def test_tapo_account_can_refresh_without_kasa(bridge, failure):
    bridge.kasa.async_get_device_list.side_effect = failure("optional login")
    bridge.tapo.async_get_device_list.return_value = [{"deviceId": "bulb"}]
    assert await bridge.async_get_devices() == [
        {"deviceId": "bulb", "cloud_type": "tapo"}
    ]


@pytest.mark.parametrize(
    "failure,expected",
    [(TPLinkCloudError, UpdateFailed), (TPLinkMFARequiredError, ConfigEntryAuthFailed)],
)
async def test_no_successful_inventory_is_a_failed_refresh(bridge, failure, expected):
    co = MagicMock()
    co.entry.options = {"local_probe": False}
    co.bridge = bridge
    bridge.kasa.async_get_device_list.side_effect = TPLinkAuthError("no Kasa")
    bridge.tapo.async_get_device_list.side_effect = failure("no Tapo")
    with pytest.raises(expected):
        await TapoCloudCoordinator._async_update_data(co)
    co._fire_presence_events.assert_not_called()
    bridge.kasa.async_get_device_list.side_effect = None
    bridge.tapo.async_get_device_list.side_effect = None
    assert await bridge.async_get_devices() == []


@pytest.mark.parametrize(
    "result", [None, {}, {"deviceList": "invalid"}, {"deviceList": [None]}]
)
async def test_malformed_inventory_is_not_a_successful_empty_list(result):
    cloud = TPLinkCloudBridge(None, None, "", "", "").tapo
    cloud._post = AsyncMock(return_value={"error_code": 0, "result": result})
    with pytest.raises(TPLinkCloudError):
        await cloud.async_get_device_list()


async def test_token_rotation_does_not_reload_options_still_do():
    hass = MagicMock()
    hass.data = {DOMAIN: {"ssl_context": MagicMock()}}
    hass.config_entries.async_forward_entry_setups = AsyncMock()
    hass.config_entries.async_reload = AsyncMock()
    entry = MagicMock()
    entry.data = {"username": "user", "password": "secret", "term_id": "terminal"}
    entry.options = {"local_probe": False}
    with (
        patch.object(tapo_cloud, "async_get_clientsession"),
        patch.object(tapo_cloud, "TapoCloudCoordinator") as coordinator,
    ):
        coordinator.return_value.async_config_entry_first_refresh = AsyncMock()
        await tapo_cloud.async_setup_entry(hass, entry)
    listener = entry.add_update_listener.call_args.args[0]
    entry.data = {**entry.data, "tapo_refresh_token": "rotated"}
    await listener(hass, entry)
    hass.config_entries.async_reload.assert_not_awaited()
    entry.options = {"local_probe": False, "scan_interval": 120}
    await listener(hass, entry)
    hass.config_entries.async_reload.assert_awaited_once_with(entry.entry_id)


@pytest.mark.parametrize("code", [-20571, "PRIVATE"])
async def test_diagnostics_show_route_and_only_numeric_errors(code):
    co = MagicMock()
    co.data = None
    co.entry.options = {"local_probe": False, "extra": "PRIVATE"}
    co.entry.data = {"password": "PRIVATE", "tapo_refresh_token": "PRIVATE"}
    co.bridge.async_get_devices = AsyncMock(
        return_value=[
            {
                "deviceId": "PRIVATE",
                "deviceType": "SMART.TAPOBULB",
                "deviceModel": "L530E",
                "status": 0,
                "appServerUrl": "https://example.org/?token=PRIVATE",
                "appServerUrlV2": "https://euw1-app-server.iot.i.tplinknbu.com",
                "deviceMac": "PRIVATE",
            }
        ]
    )
    with pytest.raises(TPLinkCloudError) as rejected:
        _thing_result({"outputParams": {"responseData": {"error_code": code}}})
    co.bridge.async_smart_request = AsyncMock(side_effect=rejected.value)
    co.data = await TapoCloudCoordinator._async_update_data(co)
    hass = SimpleNamespace(data={DOMAIN: {co.entry.entry_id: co}})
    report = await async_get_config_entry_diagnostics(hass, co.entry)
    device = report["devices"][0]
    assert device["regional_server_available"] and not device["via_thing"]
    assert device["smart_error"] == "TPLinkCloudError"
    assert device["smart_error_code"] == (code if type(code) is int else None)
    assert device["online"] is None
    co.data["PRIVATE"].sysinfo = {
        "mic_mac": "PRIVATE",
        "children": [{"id": "PRIVATE"}],
        "light_state": {"brightness": 55, "ssid": "PRIVATE"},
    }
    second = await async_get_config_entry_diagnostics(hass, co.entry)
    assert second["devices"][0]["sysinfo"] == {
        "light_state": {"brightness": 55},
        "child_count": 1,
    }
    for exported in (report, second):
        assert "PRIVATE" not in json.dumps(exported)
        assert "https://" not in json.dumps(exported)


async def test_bad_record_does_not_hide_healthy_devices():
    cloud = TPLinkCloudBridge(None, None, "", "", "").tapo
    bulb = {"deviceId": "bulb"}
    cloud._post = AsyncMock(
        return_value={"error_code": 0, "result": {"deviceList": [None, {}, bulb]}}
    )
    assert await cloud.async_get_device_list() == [bulb]
