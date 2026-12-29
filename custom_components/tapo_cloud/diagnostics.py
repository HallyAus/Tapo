"""Diagnostics for Tapo & Kasa Cloud Bridge."""

from __future__ import annotations

from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant

from .api import thing_server
from .const import (
    CONF_KASA_REFRESH_TOKEN,
    CONF_LOCAL_PROBE,
    CONF_SCAN_INTERVAL,
    CONF_TAPO_REFRESH_TOKEN,
    DOMAIN,
)
from .coordinator import TapoCloudCoordinator

_INFO_FIELDS = (
    "deviceType",
    "deviceModel",
    "deviceHwVer",
    "fwVer",
    "cloud_type",
    "status",
)
_SYSINFO_FIELDS = ("relay_state", "is_dimmable", "is_color", "is_variable_color_temp")
_LIGHT_FIELDS = ("on_off", "brightness", "color_temp", "hue", "saturation")


def _fields(data: dict[str, Any], keys: tuple[str, ...]) -> dict[str, Any]:
    """Only export expected scalars, never raw account, device or child payloads."""
    return {k: data[k] for k in keys if type(data.get(k)) in (str, bool, int, float)}


def _state(info: dict[str, Any] | None) -> dict[str, Any] | None:
    if not info:
        return None
    state = _fields(info, _SYSINFO_FIELDS)
    if isinstance(light := info.get("light_state"), dict):
        state["light_state"] = _fields(light, _LIGHT_FIELDS)
    if isinstance(children := info.get("children"), list):
        state["child_count"] = len(children)
    return state


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: ConfigEntry
) -> dict[str, Any]:
    """Expose route selection and error codes without endpoint URLs or identifiers."""
    coordinator: TapoCloudCoordinator = hass.data[DOMAIN][entry.entry_id]
    devices = [
        {
            "info": _fields(device.info, _INFO_FIELDS),
            "sysinfo": _state(device.sysinfo),
            "emeter": _fields(device.emeter, ("power", "current", "voltage", "total"))
            if device.emeter
            else None,
            "emeter_supported": device.emeter_supported,
            "online": device.connectivity,
            "regional_server_available": thing_server(device.info) is not None,
            "via_thing": device.via_thing,
            "smart_error": device.smart_error,
            "smart_error_code": device.smart_error_code,
        }
        for device in (coordinator.data or {}).values()
    ]
    return {
        "entry": {
            "has_kasa_refresh_token": bool(entry.data.get(CONF_KASA_REFRESH_TOKEN)),
            "has_tapo_refresh_token": bool(entry.data.get(CONF_TAPO_REFRESH_TOKEN)),
        },
        "options": _fields(dict(entry.options), (CONF_LOCAL_PROBE, CONF_SCAN_INTERVAL)),
        "devices": devices,
    }
