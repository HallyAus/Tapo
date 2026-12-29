"""Read-only hub child discovery with synthetic SMART result fixtures."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from homeassistant.helpers.update_coordinator import UpdateFailed

from custom_components.tapo_cloud.api import TPLinkCloudError
from custom_components.tapo_cloud.const import DOMAIN
from custom_components.tapo_cloud.coordinator import TapoCloudCoordinator
from custom_components.tapo_cloud.hub import is_kh100, read_valves
from custom_components.tapo_cloud.sensor import async_setup_entry

HUB = {
    "deviceId": "hub",
    "deviceType": "SMART.KASAHUB",
    "deviceModel": "KH100(EU)",
    "status": 0,
    "appServerUrlV2": "https://euw1-app-server.iot.i.tplinknbu.com",
}
VALVE = {
    "device_id": "child",
    "parent_device_id": "hub",
    "model": "KE100",
    "type": "SMART.KASAENERGY",
    "nickname": "SGFsbA==",
    "status": "online",
    "temp_unit": "celsius",
    "current_temp": 0,
    "battery_percentage": 0,
    "target_temp": 21,
}
PAGE = {"child_device_list": [VALVE], "start_index": 0, "sum": 1}


def test_hub_type_and_model_must_match():
    assert is_kh100(HUB)
    assert not is_kh100(dict(HUB, deviceType="SMART.KASAPLUG"))
    assert not is_kh100(dict(HUB, deviceModel="KH1000"))
    assert not is_kh100(dict(HUB, deviceModel=[]))


async def test_paged_child_list_filters_other_devices_and_invalid_readings():
    rows = [
        None,
        dict(VALVE, parent_device_id="other"),
        dict(VALVE, model="other"),
        dict(VALVE, device_id="../child"),
        dict(VALVE, device_id="hub"),
        dict(VALVE, device_id="b", temp_unit="fahrenheit", current_temp=68),
        dict(VALVE, device_id="c", temp_unit="?", battery_percentage=True),
        dict(VALVE, device_id="d", current_temp=float("nan"), battery_percentage=101),
        dict(VALVE, device_id="e", current_temp=True, battery_percentage=-1),
        dict(VALVE, current_temp=40),
    ]
    fetch = AsyncMock(
        side_effect=[
            dict(PAGE, sum=11),
            {"start_index": 1, "sum": 11, "child_device_list": rows},
        ]
    )
    valves = await read_valves("hub", fetch)
    assert set(valves) == {"child", "b", "c", "d", "e"}
    assert valves["child"].temperature == 0
    assert valves["b"].temperature == 20
    for key in ("c", "d", "e"):
        assert valves[key].temperature is None and valves[key].battery is None
    assert [call.args[0] for call in fetch.await_args_list] == [
        {"method": "get_child_device_list", "params": {"start_index": i}}
        for i in (0, 1)
    ]


@pytest.mark.parametrize(
    "page",
    [
        {},
        None,
        dict(PAGE, sum=True),
        dict(PAGE, sum=100000),
        dict(PAGE, start_index=1),
        dict(PAGE, child_device_list=[]),
    ],
)
async def test_invalid_page_does_not_loop(page):
    fetch = AsyncMock(return_value=page)
    assert await read_valves("hub", fetch) is None
    assert fetch.await_count == 1


@pytest.mark.parametrize("failure", [TPLinkCloudError("unknown"), TimeoutError(), {}])
async def test_child_sensors_link_to_hub_and_recover_independently(failure):
    coordinator = MagicMock()
    coordinator.data = {}
    coordinator.last_update_success = True
    coordinator.entry.options = {"local_probe": False}
    bridge = coordinator.bridge
    bridge.async_get_devices = AsyncMock(
        return_value=[
            HUB,
            {"deviceId": "plug", "deviceType": "IOT.SMARTPLUGSWITCH", "status": 1},
        ]
    )
    bridge.async_device_request = AsyncMock(
        return_value={"system": {"get_sysinfo": {"relay_state": 1}}}
    )
    coordinator._async_fetch_emeter = AsyncMock()
    bridge.async_smart_request = AsyncMock(
        side_effect=[
            dict(PAGE, child_device_list=[dict(VALVE, battery_percentage=None)]),
            failure,
            dict(PAGE, child_device_list=[dict(VALVE, status="offline")]),
            PAGE,
        ]
    )

    async def poll():
        coordinator.data = await TapoCloudCoordinator._async_update_data(coordinator)
        assert set(coordinator.data) == {"hub", "plug"}
        assert coordinator.data["plug"].sysinfo == {"relay_state": 1}

    await poll()
    hass = SimpleNamespace(data={DOMAIN: {"entry": coordinator}})
    entry = SimpleNamespace(entry_id="entry", async_on_unload=MagicMock())
    entities = []
    await async_setup_entry(hass, entry, entities.extend)
    sync = coordinator.async_add_listener.call_args.args[0]
    (temp,) = entities
    assert temp.unique_id == "hub:child_temperature"
    assert temp.device_info["identifiers"] == {(DOMAIN, "hub:child")}
    assert temp.device_info["via_device"] == (DOMAIN, "hub")
    assert temp.device_info["name"] == "Hall"
    assert temp.available and temp.native_value == 0
    await poll()
    sync()
    assert not temp.available and temp.native_value is None
    await poll()
    sync()
    assert not temp.available and temp.native_value is None
    await poll()
    sync()
    sync()
    assert len(entities) == 2 and entities[0] is temp and temp.available
    assert entities[1].unique_id == "hub:child_battery"
    assert entities[1].available and entities[1].native_value == 0
    for key in ("hub", "hub:child"):
        with pytest.raises(UpdateFailed):
            await TapoCloudCoordinator.async_send_command(coordinator, key, {})
    assert bridge.async_smart_request.await_count == 4
    for call in bridge.async_smart_request.await_args_list:
        assert call.args == (
            HUB,
            {"method": "get_child_device_list", "params": {"start_index": 0}},
        )
    for call in bridge.async_device_request.await_args_list:
        assert call.args[0]["deviceId"] == "plug"


@pytest.mark.parametrize("total", [None, 2, 4])
async def test_inconsistent_child_totals_discard_partial_poll(total):
    last = {"child_device_list": [dict(VALVE, device_id="second")], "start_index": 1}
    if total is not None:
        last["sum"] = total
    fetch = AsyncMock(side_effect=[dict(PAGE, sum=3), last])
    assert await read_valves("hub", fetch) is None
    assert fetch.await_count == 2
