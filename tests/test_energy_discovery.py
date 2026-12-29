"""Energy sensor discovery across partial and failed meter polls."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components.tapo_cloud.const import DOMAIN
from custom_components.tapo_cloud.coordinator import CloudDevice, TapoCloudCoordinator
from custom_components.tapo_cloud.sensor import async_setup_entry


def meter(device_id, readings):
    return CloudDevice(
        info={"deviceId": device_id, "status": 1},
        emeter_supported=True,
        emeter=readings,
    )


async def setup_sensors(devices, add_entities=None):
    coordinator = MagicMock()
    coordinator.data = devices
    coordinator.last_update_success = True
    hass = SimpleNamespace(data={DOMAIN: {"entry": coordinator}})
    entry = SimpleNamespace(entry_id="entry", async_on_unload=MagicMock())
    entities = []
    await async_setup_entry(hass, entry, add_entities or entities.extend)
    return entities, coordinator.async_add_listener.call_args.args[0]


async def test_new_readings_are_discovered_per_meter_including_zero():
    devices = {"a": meter("a", {"power": 0}), "b": meter("b", {"power": 10})}
    entities, sync = await setup_sensors(devices)
    assert [entity.unique_id for entity in entities] == [
        "a_current_power",
        "b_current_power",
    ]
    assert [entity.native_value for entity in entities] == [0, 10]

    devices["a"] = meter("a", {"power": 3, "total": 0, "current": 0, "voltage": 230})
    devices["b"] = meter("b", {"power": 2, "total": 1.5})
    sync()
    sync()
    assert len(entities) == 6
    assert {entity.unique_id: entity.native_value for entity in entities} == {
        "a_current_power": 3,
        "a_voltage": 230,
        "a_current": 0,
        "a_total_energy": 0,
        "b_current_power": 2,
        "b_total_energy": 1.5,
    }


async def test_failed_meter_poll_and_recovery_reuse_existing_sensors():
    devices = {"a": meter("a", None)}
    entities, sync = await setup_sensors(devices)
    assert not entities
    devices["a"] = meter("a", {"power": 5, "total": None})
    sync()
    (power,) = entities
    assert power.native_value == 5

    devices["a"] = meter("a", None)
    sync()
    assert power.native_value is None
    devices.clear()
    sync()
    assert not power.available

    devices["a"] = meter("a", {"power": 0, "total": 12.5})
    sync()
    sync()
    assert len(entities) == 2
    assert entities[0] is power and power.available and power.native_value == 0
    assert entities[1].unique_id == "a_total_energy"
    assert entities[1].native_value == 12.5


async def test_rejected_batch_can_be_retried_without_resubmitting_old_sensors():
    devices = {"a": meter("a", {"power": 0})}
    add = MagicMock(side_effect=[None, RuntimeError("batch rejected"), None])
    _, sync = await setup_sensors(devices, add)
    devices["a"] = meter("a", {"power": 1, "current": 0, "total": 0})
    with pytest.raises(RuntimeError, match="batch rejected"):
        sync()
    sync()
    sync()
    assert [
        [entity.unique_id for entity in call.args[0]] for call in add.call_args_list
    ] == [
        ["a_current_power"],
        ["a_current", "a_total_energy"],
        ["a_current", "a_total_energy"],
    ]


async def test_late_readings_after_meter_backoff_and_recovery():
    devices = {}
    entities, sync = await setup_sensors(devices)
    coordinator = MagicMock()
    coordinator._emeter_support = {}
    coordinator._emeter_failures = {}
    coordinator._emeter_skip_polls = {}
    request = coordinator.bridge.async_device_request = AsyncMock(
        side_effect=[
            None,
            None,
            {"emeter": {"get_realtime": {"power_mw": 0, "current_ma": None}}},
            None,
            {
                "emeter": {
                    "get_realtime": {"power_mw": 500, "current_ma": 0, "total_wh": 20}
                }
            },
        ]
    )

    async def poll():
        device = meter("a", None)
        device.emeter_supported = None
        device.info["deviceModel"] = "P110"
        await TapoCloudCoordinator._async_fetch_emeter(coordinator, device)
        devices["a"] = device
        sync()
        sync()

    for _ in range(3):
        await poll()
        assert not entities
    assert request.await_count == 2
    await poll()
    (power,) = entities
    assert power.native_value == 0
    await poll()
    assert power.native_value is None
    await poll()
    assert request.await_count == 5
    assert entities[0] is power
    assert len(entities) == 3
    assert {e.unique_id: e.native_value for e in entities} == {
        "a_current_power": 0.5,
        "a_current": 0,
        "a_total_energy": 0.02,
    }
