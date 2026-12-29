"""Connectivity, control and alert behaviour across cloud polls."""

from unittest.mock import AsyncMock, MagicMock

import pytest
from homeassistant.helpers.update_coordinator import UpdateFailed

from custom_components.tapo_cloud.api import TPLinkCloudError
from custom_components.tapo_cloud.binary_sensor import TapoCloudConnectivitySensor
from custom_components.tapo_cloud.const import EVENT_DEVICE_OFFLINE, EVENT_DEVICE_ONLINE
from custom_components.tapo_cloud.coordinator import TapoCloudCoordinator
from custom_components.tapo_cloud.light import TapoCloudLight

BULB = {
    "deviceId": "bulb",
    "deviceType": "SMART.TAPOBULB",
    "status": 0,
    "appServerUrlV2": "https://euw1-app-server.iot.i.tplinknbu.com",
}


def coordinator_for(*results):
    coordinator = MagicMock()
    coordinator.data = None
    coordinator.last_update_success = True
    coordinator.entry.options = {"local_probe": False}
    coordinator.bridge.async_get_devices = AsyncMock(return_value=[BULB.copy()])
    coordinator.bridge.async_smart_request = AsyncMock(side_effect=results)
    coordinator.bridge.async_device_request = AsyncMock()
    coordinator._async_fetch_emeter = AsyncMock()
    coordinator._fire_presence_events = (
        TapoCloudCoordinator._fire_presence_events.__get__(coordinator)
    )
    return coordinator


async def poll(coordinator):
    coordinator.data = await TapoCloudCoordinator._async_update_data(coordinator)
    return TapoCloudConnectivitySensor(coordinator, "bulb").is_on


def events(coordinator):
    return [call.args[0] for call in coordinator.hass.bus.async_fire.call_args_list]


@pytest.mark.parametrize("failure", [TPLinkCloudError("timeout"), {"device_on": 1}])
async def test_single_miss_is_unknown_and_blocks_both_transports(failure):
    coordinator = coordinator_for({"device_on": True}, failure, {"device_on": False})
    light = TapoCloudLight(coordinator, "bulb")
    assert await poll(coordinator) is True
    assert light.available and light.is_on
    assert await poll(coordinator) is None
    assert not light.available and light.is_on is None
    with pytest.raises(UpdateFailed):
        await TapoCloudCoordinator.async_send_command(
            coordinator, "bulb", {"system": {"set_relay_state": {"state": 1}}}
        )
    assert coordinator.bridge.async_smart_request.await_count == 2
    coordinator.bridge.async_device_request.assert_not_awaited()
    assert await poll(coordinator) is True
    assert light.available and light.is_on is False
    assert not events(coordinator)


async def test_two_misses_and_recovery_fire_one_event_each():
    timeout = TPLinkCloudError("timeout")
    coordinator = coordinator_for(
        {"device_on": True}, timeout, timeout, timeout, {"device_on": False}
    )
    assert await poll(coordinator) is True
    assert await poll(coordinator) is None
    assert not events(coordinator)
    assert await poll(coordinator) is False
    assert events(coordinator) == [EVENT_DEVICE_OFFLINE]
    assert await poll(coordinator) is False
    assert await poll(coordinator) is True
    assert events(coordinator) == [EVENT_DEVICE_OFFLINE, EVENT_DEVICE_ONLINE]


async def test_first_success_after_unknown_does_not_announce_a_reconnect():
    coordinator = coordinator_for(TPLinkCloudError("timeout"), {"device_on": False})
    assert await poll(coordinator) is None
    assert await poll(coordinator) is True
    assert not events(coordinator)


async def test_one_missing_regional_route_does_not_disconnect_a_working_bulb():
    coordinator = coordinator_for({"device_on": False}, {"device_on": False})
    coordinator.bridge.async_get_devices.side_effect = [
        [BULB.copy()],
        [dict(BULB, appServerUrlV2=None)],
        [BULB.copy()],
    ]
    assert await poll(coordinator) is True
    assert await poll(coordinator) is None
    assert not TapoCloudLight(coordinator, "bulb").available
    assert await poll(coordinator) is True
    assert not events(coordinator)
    assert coordinator.bridge.async_smart_request.await_count == 2
    coordinator.bridge.async_device_request.assert_not_awaited()


@pytest.mark.parametrize(
    ("result", "reason", "code"),
    [
        ({"device_on": "false"}, "invalid_device_on", None),
        (TPLinkCloudError("private", -20571), "TPLinkCloudError", -20571),
        (TPLinkCloudError("private", True), "TPLinkCloudError", None),
    ],
)
async def test_smart_error_summary_is_limited_and_cleared_on_recovery(
    result, reason, code
):
    coordinator = coordinator_for(result, {"device_on": True})
    assert await poll(coordinator) is None
    bulb = coordinator.data["bulb"]
    assert bulb.smart_error == reason
    assert bulb.smart_error_code == code
    assert await poll(coordinator) is True
    bulb = coordinator.data["bulb"]
    assert bulb.smart_error is None and bulb.smart_error_code is None


async def test_failed_list_refresh_blocks_writes_from_previous_snapshot():
    coordinator = coordinator_for({"device_on": True})
    assert await poll(coordinator) is True
    # HA retains the prior snapshot when the whole coordinator update fails.
    coordinator.last_update_success = False
    with pytest.raises(UpdateFailed):
        await TapoCloudCoordinator.async_send_command(
            coordinator, "bulb", {"system": {"set_relay_state": {"state": 0}}}
        )
    coordinator.bridge.async_smart_request.assert_awaited_once()
    coordinator.bridge.async_device_request.assert_not_awaited()


async def test_legacy_status_changes_still_fire_immediately():
    coordinator = coordinator_for()
    legacy = {"deviceId": "bulb", "deviceType": "IOT.SMARTBULB"}
    coordinator.bridge.async_get_devices.side_effect = [
        [dict(legacy, status=status)] for status in (1, 0, 1)
    ]
    coordinator.bridge.async_device_request.return_value = {
        "system": {"get_sysinfo": {"relay_state": 1}}
    }
    assert await poll(coordinator) is True
    assert await poll(coordinator) is False
    assert events(coordinator) == [EVENT_DEVICE_OFFLINE]
    assert await poll(coordinator) is True
    assert events(coordinator) == [EVENT_DEVICE_OFFLINE, EVENT_DEVICE_ONLINE]
    coordinator.bridge.async_smart_request.assert_not_awaited()


async def test_l530e_brightness_and_power_round_trip_with_refresh():
    """Check the actual light entity and cloud command translation together."""
    co = coordinator_for(
        {"device_on": False, "brightness": 55},
        {},
        {"device_on": True, "brightness": 80},
        {},
        {"device_on": False, "brightness": 80},
    )
    co.async_send_command = TapoCloudCoordinator.async_send_command.__get__(co)
    co.async_request_refresh = AsyncMock()
    co.bridge.async_get_devices.return_value = [dict(BULB, deviceModel="L530E")]
    assert await poll(co) is True
    light = TapoCloudLight(co, "bulb")
    assert light.available and not light.is_on
    await light.async_turn_on(brightness=204)
    co.bridge.async_smart_request.assert_awaited_with(
        co.data["bulb"].info,
        {"method": "set_device_info", "params": {"device_on": True, "brightness": 80}},
    )
    co.async_request_refresh.assert_awaited_once()
    assert await poll(co) is True
    assert light.is_on and light.brightness == 204
    await light.async_turn_off()
    co.bridge.async_smart_request.assert_awaited_with(
        co.data["bulb"].info,
        {"method": "set_device_info", "params": {"device_on": False}},
    )
    assert co.async_request_refresh.await_count == 2
    assert await poll(co) is True
    assert light.available and not light.is_on
    assert not events(co)
    co.bridge.async_device_request.assert_not_awaited()


async def test_rate_limit_does_not_fire_offline_event_or_allow_control():
    from custom_components.tapo_cloud.api import TPLinkRateLimited

    co = coordinator_for(
        {"device_on": True},
        TPLinkRateLimited(120),
        TPLinkRateLimited(60),
        {"device_on": False},
    )
    assert await poll(co) is True
    for _ in range(2):
        assert await poll(co) is None
        assert not TapoCloudLight(co, "bulb").available
    assert await poll(co) is True
    assert not events(co)
