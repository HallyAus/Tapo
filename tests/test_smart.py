"""Regression tests for SMART devices reported offline by getDeviceList."""
from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components.tapo_cloud.api import (
    TPLinkCloud,
    TPLinkCloudBridge,
    TPLinkCloudError,
    TPLinkTokenExpiredError,
    _thing_result,
    thing_server,
)
from custom_components.tapo_cloud.coordinator import TapoCloudCoordinator
from custom_components.tapo_cloud.light import LIGHT_SERVICE

SERVER = "https://euw1-app-server.iot.i.tplinknbu.com"
BULB = {
    "deviceId": "example",
    "deviceType": "SMART.TAPOBULB",
    "deviceModel": "L530E",
    "status": 0,
    "cloud_type": "kasa",
    "appServerUrlV2": SERVER,
}


def coordinator_for(device, *results):
    coordinator = MagicMock()
    coordinator.entry.options = {"local_probe": False}
    coordinator.bridge.async_get_devices = AsyncMock(return_value=[device.copy()])
    coordinator.bridge.async_smart_request = AsyncMock(side_effect=results)
    coordinator.bridge.async_device_request = AsyncMock()
    return coordinator


async def poll(coordinator):
    coordinator.data = await TapoCloudCoordinator._async_update_data(coordinator)
    return next(iter(coordinator.data.values()))


async def test_off_bulb_is_connected_and_write_uses_same_transport():
    coordinator = coordinator_for(
        BULB, {"device_on": False, "brightness": 55, "ssid": "private"}, {}
    )
    bulb = await poll(coordinator)
    assert bulb.online and bulb.info["status"] == 0
    assert bulb.sysinfo["light_state"] == {"on_off": 0, "brightness": 55}
    assert "ssid" not in bulb.sysinfo
    coordinator.bridge.async_smart_request.assert_awaited_once_with(
        bulb.info, {"method": "get_device_info"}
    )
    await TapoCloudCoordinator.async_send_command(
        coordinator, "example",
        {LIGHT_SERVICE: {"transition_light_state": {"on_off": 1, "brightness": 80}}},
    )
    coordinator.bridge.async_smart_request.assert_awaited_with(
        bulb.info, {"method": "set_device_info", "params": {"device_on": True, "brightness": 80}}
    )
    coordinator.bridge.async_device_request.assert_not_awaited()


@pytest.mark.parametrize("failure", [
    {}, {"device_on": "false"}, TPLinkCloudError("offline", -20571)
])
async def test_no_stale_online_state_after_failed_refresh(failure):
    coordinator = coordinator_for(BULB, {"device_on": True}, failure)
    assert (await poll(coordinator)).online
    bulb = await poll(coordinator)
    assert not bulb.online and bulb.sysinfo is None
    coordinator.bridge.async_device_request.assert_not_awaited()


async def test_failed_switch_write_is_not_replayed():
    coordinator = coordinator_for(
        dict(BULB, deviceType="SMART.TAPOPLUG"), {"device_on": True},
        TPLinkCloudError("timeout"),
    )
    assert (await poll(coordinator)).sysinfo == {"relay_state": 1}
    with pytest.raises(TPLinkCloudError):
        await TapoCloudCoordinator.async_send_command(
            coordinator, "example", {"system": {"set_relay_state": {"state": 0}}}
        )
    assert coordinator.bridge.async_smart_request.await_count == 2
    coordinator.bridge.async_device_request.assert_not_awaited()


@pytest.mark.parametrize("fields", [
    {"deviceType": "SMART.IPCAMERA"}, {"deviceType": "IOT.SMARTBULB"},
    {"appServerUrlV2": None}, {"appServerUrlV2": SERVER + ".example.org"},
    {"appServerUrlV2": SERVER + "/redirect"}, {"deviceId": "../bad"},
])
async def test_skip_ineligible_routes(fields):
    coordinator = coordinator_for({**BULB, **fields})
    assert not (await poll(coordinator)).online
    coordinator.bridge.async_smart_request.assert_not_awaited()


async def test_duplicate_keeps_legacy_route_and_adds_regional_server():
    bridge = MagicMock()
    bridge._async_call = AsyncMock(side_effect=[
        [{**BULB, "appServerUrlV2": None, "appServerUrl": "https://example.org"}],
        [BULB.copy()],
    ])
    device, = await TPLinkCloudBridge.async_get_devices(bridge)
    assert device["cloud_type"] == "kasa"
    assert device["appServerUrl"] == "https://example.org"
    assert thing_server(device) == SERVER


def envelope(item):
    return {"outputParams": {"responseData": {"result": {"responses": [item]}}}}


@pytest.mark.parametrize("bad", [
    None, {"outputParams": None}, envelope({"error_code": -1}),
    envelope({}), envelope({"error_code": 0, "result": []}),
])
def test_bad_service_reply(bad):
    with pytest.raises(TPLinkCloudError):
        _thing_result(bad)


@pytest.mark.parametrize("status", [200, 401])
async def test_service_endpoint_and_refresh_signal(status):
    cloud = MagicMock()
    cloud._term_id = "test"
    cloud._app_type = "Tapo"
    response = cloud._session.post.return_value.__aenter__.return_value
    response.status = status
    response.json = AsyncMock(return_value=envelope({
        "error_code": 0, "result": {"device_on": True},
    }))
    command = {"method": "get_device_info"}
    call = TPLinkCloud.async_thing_service(cloud, SERVER, "example", command)
    if status == 401:
        with pytest.raises(TPLinkTokenExpiredError):
            await call
    else:
        assert await call == {"device_on": True}
    args, kwargs = cloud._session.post.call_args
    assert args == (SERVER + "/v1/things/example/services-sync",)
    assert not kwargs["allow_redirects"]
    assert kwargs["json"]["inputParams"]["requestData"]["params"]["requests"] == [command]

async def test_online_smart_device_keeps_working_legacy_route():
    coordinator = coordinator_for(dict(BULB, status=1))
    coordinator.bridge.async_device_request.return_value = {
        "system": {"get_sysinfo": {"relay_state": 1}}
    }
    coordinator._async_fetch_emeter = AsyncMock()
    bulb = await poll(coordinator)
    assert bulb.online and not bulb.via_thing
    assert bulb.sysinfo == {"relay_state": 1}
    coordinator.bridge.async_smart_request.assert_not_awaited()
