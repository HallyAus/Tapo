"""Energy sensor discovery across partial and failed meter polls."""
from types import SimpleNamespace
from unittest.mock import MagicMock

from custom_components.tapo_cloud.const import DOMAIN
from custom_components.tapo_cloud.coordinator import CloudDevice
from custom_components.tapo_cloud.sensor import async_setup_entry


def meter(device_id, readings):
    return CloudDevice(
        info={"deviceId": device_id, "status": 1},
        emeter_supported=True,
        emeter=readings,
    )


async def setup_sensors(devices):
    coordinator = MagicMock()
    coordinator.data = devices
    coordinator.last_update_success = True
    hass = SimpleNamespace(data={DOMAIN: {"entry": coordinator}})
    entry = SimpleNamespace(entry_id="entry", async_on_unload=MagicMock())
    entities = []
    await async_setup_entry(hass, entry, entities.extend)
    return entities, coordinator.async_add_listener.call_args.args[0]


async def test_new_readings_are_discovered_per_meter_including_zero():
    devices = {"a": meter("a", {"power": 0}), "b": meter("b", {"power": 10})}
    entities, sync = await setup_sensors(devices)
    assert [entity.unique_id for entity in entities] == [
        "a_current_power", "b_current_power"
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
