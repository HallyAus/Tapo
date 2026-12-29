"""Sensor platform: energy monitoring readings via the cloud."""
from __future__ import annotations

from dataclasses import dataclass

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import (
    PERCENTAGE,
    UnitOfElectricCurrent,
    UnitOfElectricPotential,
    UnitOfEnergy,
    UnitOfPower,
    UnitOfTemperature,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN
from .coordinator import TapoCloudCoordinator
from .entity import TapoCloudEntity
from .hub import Valve


@dataclass(frozen=True, kw_only=True)
class TapoCloudSensorDescription(SensorEntityDescription):
    """Describes one emeter reading."""

    emeter_key: str


SENSOR_DESCRIPTIONS: tuple[TapoCloudSensorDescription, ...] = (
    TapoCloudSensorDescription(
        key="current_power",
        emeter_key="power",
        translation_key="current_power",
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfPower.WATT,
        suggested_display_precision=1,
    ),
    TapoCloudSensorDescription(
        key="voltage",
        emeter_key="voltage",
        translation_key="voltage",
        device_class=SensorDeviceClass.VOLTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        suggested_display_precision=1,
        entity_registry_enabled_default=False,
    ),
    TapoCloudSensorDescription(
        key="current",
        emeter_key="current",
        translation_key="current",
        device_class=SensorDeviceClass.CURRENT,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
        suggested_display_precision=2,
        entity_registry_enabled_default=False,
    ),
    TapoCloudSensorDescription(
        key="total_energy",
        emeter_key="total",
        translation_key="total_energy",
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        suggested_display_precision=3,
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    coordinator: TapoCloudCoordinator = hass.data[DOMAIN][entry.entry_id]
    # A meter can report only a subset of its readings on the first poll.
    known: set[tuple[str, str]] = set()

    @callback
    def _sync_entities() -> None:
        new_entities: list[SensorEntity] = []
        new_keys: set[tuple[str, str]] = set()
        for device_id, device in (coordinator.data or {}).items():
            for child_id, valve in device.valves.items():
                for reading in VALVE_READINGS:
                    key = (f"{device_id}:{child_id}", reading.key)
                    if key in known or getattr(valve, reading.key) is None:
                        continue
                    new_keys.add(key)
                    new_entities.append(
                        ValveSensor(coordinator, device_id, child_id, reading)
                    )
            if not device.emeter_supported or not device.emeter:
                continue
            for description in SENSOR_DESCRIPTIONS:
                key = (device_id, description.key)
                if key in known or device.emeter.get(description.emeter_key) is None:
                    continue
                new_keys.add(key)
                new_entities.append(TapoCloudSensor(coordinator, device_id, description))
        if new_entities:
            async_add_entities(new_entities)
            # A rejected batch must be eligible for the next coordinator update.
            known.update(new_keys)

    _sync_entities()
    entry.async_on_unload(coordinator.async_add_listener(_sync_entities))


class TapoCloudSensor(TapoCloudEntity, SensorEntity):
    """One energy-monitoring reading."""

    entity_description: TapoCloudSensorDescription

    def __init__(
        self,
        coordinator: TapoCloudCoordinator,
        device_id: str,
        description: TapoCloudSensorDescription,
    ) -> None:
        super().__init__(coordinator, device_id)
        self.entity_description = description
        self._attr_unique_id = f"{device_id}_{description.key}"

    @property
    def native_value(self) -> float | None:
        device = self.device
        if device is None or not device.emeter:
            return None
        return device.emeter.get(self.entity_description.emeter_key)


VALVE_READINGS = (
    SensorEntityDescription(
        key="temperature",
        device_class=SensorDeviceClass.TEMPERATURE,
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=1,
    ),
    SensorEntityDescription(
        key="battery",
        device_class=SensorDeviceClass.BATTERY,
        native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
    ),
)


class ValveSensor(TapoCloudEntity, SensorEntity):
    """A read-only measurement reported by a valve's parent hub."""

    def __init__(
        self,
        coordinator: TapoCloudCoordinator,
        hub_id: str,
        child_id: str,
        description: SensorEntityDescription,
    ) -> None:
        super().__init__(coordinator, hub_id)
        self._child_id = child_id
        self._identifier = f"{hub_id}:{child_id}"
        self.entity_description = description
        self._attr_unique_id = f"{self._identifier}_{description.key}"

    @property
    def valve(self) -> Valve | None:
        return hub.valves.get(self._child_id) if (hub := self.device) else None

    @property
    def device_info(self) -> DeviceInfo | None:
        if (valve := self.valve) is None:
            return None
        return DeviceInfo(
            identifiers={(DOMAIN, self._identifier)},
            via_device=(DOMAIN, self._device_id),
            name=valve.name,
            manufacturer="TP-Link",
            model="KE100",
        )

    @property
    def available(self) -> bool:
        return super().available and (valve := self.valve) is not None and valve.online

    @property
    def native_value(self) -> float | None:
        if (valve := self.valve) is None or not valve.online:
            return None
        return getattr(valve, self.entity_description.key)
