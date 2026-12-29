"""Data update coordinator polling device state through the TP-Link cloud."""
from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from datetime import timedelta
from inspect import signature
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .api import (
    TPLinkAuthError,
    TPLinkCloudBridge,
    TPLinkCloudError,
    TPLinkMFARequiredError,
    TPLinkRateLimited,
    thing_server,
)
from .const import (
    CONF_KASA_HOST,
    CONF_KASA_REFRESH_TOKEN,
    CONF_LOCAL_PROBE,
    CONF_TAPO_HOST,
    CONF_TAPO_REFRESH_TOKEN,
    DEFAULT_LOCAL_PROBE,
    DOMAIN,
    EMETER_MODEL_PREFIXES,
    EVENT_DEVICE_OFFLINE,
    EVENT_DEVICE_ONLINE,
    LIGHT_DEVICE_TYPES,
    STATUS_ONLINE,
)
from .discovery import LocalInfo, async_probe_local, normalize_mac
from .hub import Valve, is_kh100, read_valves
from .regional import SMART_TYPES

_LOGGER = logging.getLogger(__name__)

# Limit concurrent cloud requests per refresh cycle.
_MAX_CONCURRENCY = 6
_SUPPORTS_RETRY_AFTER = "retry_after" in signature(UpdateFailed.__init__).parameters

SYSINFO_REQUEST = {"system": {"get_sysinfo": None}}
EMETER_REQUEST = {"emeter": {"get_realtime": {}}}


@dataclass
class CloudDevice:
    """State snapshot for one cloud device."""

    info: dict[str, Any]
    sysinfo: dict[str, Any] | None = None
    emeter: dict[str, Any] | None = None
    emeter_supported: bool | None = None
    local: LocalInfo | None = None
    via_thing: bool = False
    presence_uncertain: bool = False
    last_known_online: bool | None = None
    smart_error: str | None = None
    smart_error_code: int | None = None
    valves: dict[str, Valve] = field(default_factory=dict)

    @property
    def device_id(self) -> str:
        return self.info["deviceId"]

    @property
    def alias(self) -> str:
        # Device-list alias can lag behind; sysinfo alias is authoritative.
        if self.sysinfo and self.sysinfo.get("alias"):
            return self.sysinfo["alias"]
        return self.info.get("alias") or self.info.get("deviceName") or self.device_id

    @property
    def model(self) -> str:
        return self.info.get("deviceModel") or "Unknown"

    @property
    def device_type(self) -> str:
        kind = self.info.get("deviceType")
        return kind if isinstance(kind, str) else ""

    @property
    def online(self) -> bool:
        return self.via_thing or self.info.get("status") == STATUS_ONLINE

    @property
    def connectivity(self) -> bool | None:
        """Report an inconclusive SMART poll as unknown to automations."""
        return None if self.presence_uncertain else self.online

    @property
    def children(self) -> list[dict[str, Any]]:
        if self.sysinfo:
            return self.sysinfo.get("children") or []
        return []


def _smart_state(info: dict[str, Any], bulb: bool) -> dict[str, Any] | None:
    """Expose only the state fields the existing light and switch entities use."""
    if not isinstance(info.get("device_on"), bool):
        return None
    state = int(info["device_on"])
    if not bulb:
        return {"relay_state": state}
    light = {"on_off": state}
    for key in ("brightness", "hue", "saturation", "color_temp"):
        if type(info.get(key)) is int:
            light[key] = info[key]
    return {
        "light_state": light,
        "is_dimmable": "brightness" in light,
        "is_color": "hue" in light and "saturation" in light,
        "is_variable_color_temp": "color_temp" in light,
    }


def _smart_command(request: dict[str, Any]) -> dict[str, Any]:
    """Translate an existing single-endpoint control without replaying writes."""
    if "context" in request or len(request) != 1:
        raise TPLinkCloudError("Unsupported SMART target")
    service = next(iter(request.values()))
    if "transition_light_state" in service:
        state = service["transition_light_state"]
        params = {
            k: state[k] for k in ("brightness", "hue", "saturation", "color_temp")
            if k in state
        }
        params["device_on"] = bool(state["on_off"])
    elif "set_relay_state" in service:
        params = {"device_on": bool(service["set_relay_state"]["state"])}
    else:
        raise TPLinkCloudError("Unsupported SMART command")
    return {"method": "set_device_info", "params": params}


def _normalize_emeter(raw: dict[str, Any]) -> dict[str, Any]:
    """Normalize emeter get_realtime fields across firmware generations.

    Older firmware reports base units (power, voltage, current, total);
    newer firmware reports milli-units (power_mw, voltage_mv, ...).
    """
    normalized: dict[str, Any] = {}
    conversions = (
        ("power", "power_mw", 1000),
        ("voltage", "voltage_mv", 1000),
        ("current", "current_ma", 1000),
        ("total", "total_wh", 1000),
    )
    for base_key, milli_key, factor in conversions:
        if raw.get(milli_key) is not None:
            normalized[base_key] = raw[milli_key] / factor
        elif raw.get(base_key) is not None:
            normalized[base_key] = raw[base_key]
    return normalized


class TapoCloudCoordinator(DataUpdateCoordinator[dict[str, CloudDevice]]):
    """Polls the TP-Link cloud for device presence and state."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        bridge: TPLinkCloudBridge,
        scan_interval: int,
    ) -> None:
        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            update_interval=timedelta(seconds=scan_interval),
        )
        self.entry = entry
        self.bridge = bridge
        self._emeter_support: dict[str, bool] = {}
        self._emeter_failures: dict[str, int] = {}
        self._emeter_skip_polls: dict[str, int] = {}

    async def _async_update_data(self) -> dict[str, CloudDevice]:
        semaphore = asyncio.Semaphore(_MAX_CONCURRENCY)

        async def fetch_state(device: CloudDevice) -> None:
            if is_kh100(device.info):
                if thing_server(device.info):
                    try:
                        async with semaphore, asyncio.timeout(12):
                            valves = await read_valves(
                                device.device_id,
                                lambda command: self.bridge.async_smart_request(
                                    device.info, command
                                ),
                            )
                    except (TPLinkCloudError, TimeoutError):
                        valves = None
                    if valves is not None:
                        device.valves = valves
                        device.via_thing = True
                        return
                # A missing child list does not establish that the hub went offline.
                device.presence_uncertain = not device.online
                return
            if device.info.get("status") == 0 and device.device_type in SMART_TYPES:
                previous = (self.data or {}).get(device.device_id)
                if not thing_server(device.info):
                    reason = device.info.get("_route_error")
                    if reason in ("directory_failed", "no_matching_thing", "no_tapo_session"):
                        device.smart_error = reason
                        code = device.info.get("_route_code")
                        device.smart_error_code = code if type(code) is int else None
                    else:
                        device.smart_error = "no_regional_route"
                    # A partial device list can omit a previously working route.
                    device.presence_uncertain = device.smart_error_code == 429 or (
                        previous is not None and previous.via_thing
                    )
                    return
                async with semaphore:
                    try:
                        info = await self.bridge.async_smart_request(
                            device.info, {"method": "get_device_info"}
                        )
                    except TPLinkCloudError as err:
                        device.smart_error = type(err).__name__
                        if type(err.error_code) is int:
                            device.smart_error_code = err.error_code
                        _LOGGER.debug(
                            "SMART state unavailable for %s (%s)",
                            device.model, device.smart_error,
                        )
                    else:
                        device.sysinfo = _smart_state(
                            info, device.device_type in LIGHT_DEVICE_TYPES
                        )
                        device.via_thing = device.sysinfo is not None
                        if not device.via_thing:
                            device.smart_error = "invalid_device_on"
                if not device.via_thing:
                    # Status 0 alone is unreliable here. Wait for a second
                    # miss before reporting offline, without reusing state.
                    device.presence_uncertain = (
                        device.smart_error_code == 429 or previous is None or previous.online
                    )
                return
            if not device.online:
                _LOGGER.debug(
                    "Skipping %s (%s): cloud reports status %r, not online",
                    device.alias,
                    device.model,
                    device.info.get("status"),
                )
                return
            async with semaphore:
                try:
                    response = await self.bridge.async_device_request(
                        device.info, SYSINFO_REQUEST
                    )
                except TPLinkCloudError as err:
                    _LOGGER.debug(
                        "get_sysinfo failed for %s (%s): %s",
                        device.alias,
                        device.model,
                        err,
                    )
                    return
                if response:
                    device.sysinfo = (response.get("system") or {}).get("get_sysinfo")
                await self._async_fetch_emeter(device)

        probe_enabled = self.entry.options.get(CONF_LOCAL_PROBE, DEFAULT_LOCAL_PROBE)
        probe_task = (
            asyncio.create_task(async_probe_local(self.hass)) if probe_enabled else None
        )
        try:
            try:
                raw_devices = await self.bridge.async_get_devices()
            except (TPLinkAuthError, TPLinkMFARequiredError) as err:
                raise ConfigEntryAuthFailed(str(err)) from err
            except TPLinkCloudError as err:
                if isinstance(err, TPLinkRateLimited) and _SUPPORTS_RETRY_AFTER:
                    raise UpdateFailed(str(err), retry_after=err.retry_after) from err
                raise UpdateFailed(f"TP-Link cloud unreachable: {err}") from err

            devices = {
                raw["deviceId"]: CloudDevice(info=raw)
                for raw in raw_devices
                if raw.get("deviceId")
            }
            await asyncio.gather(*(fetch_state(device) for device in devices.values()))
        except BaseException:
            # A failed or cancelled poll must not leave discovery sockets running.
            if probe_task:
                probe_task.cancel()
                await asyncio.gather(probe_task, return_exceptions=True)
            raise

        if probe_task:
            try:
                local_results = await probe_task
            except Exception:  # noqa: BLE001 — probe is strictly best-effort
                local_results = {}
            for device in devices.values():
                mac = normalize_mac(device.info.get("deviceMac"))
                if mac and mac in local_results:
                    device.local = local_results[mac]

        self._fire_presence_events(devices)
        self._persist_refresh_tokens()
        return devices

    async def _async_fetch_emeter(self, device: CloudDevice) -> None:
        """Fetch energy readings for devices that support them.

        Probe known energy-monitoring models on the normal polling schedule,
        or a sysinfo feature string containing ENE.
        """
        device_id = device.device_id
        supported = self._emeter_support.get(device_id)
        if supported is None:
            feature = (device.sysinfo or {}).get("feature") or ""
            supported = "ENE" in feature or device.model.upper().startswith(
                EMETER_MODEL_PREFIXES
            )
        if not supported:
            device.emeter_supported = False
            return
        remaining = self._emeter_skip_polls.get(device_id, 0)
        if remaining:
            self._emeter_skip_polls[device_id] = remaining - 1
            return
        try:
            response = await self.bridge.async_device_request(
                device.info, EMETER_REQUEST
            )
        except TPLinkCloudError:
            response = None
        realtime = ((response or {}).get("emeter") or {}).get("get_realtime")
        if realtime and realtime.get("err_code", 0) == 0:
            device.emeter = _normalize_emeter(realtime)
            device.emeter_supported = True
            self._emeter_support[device_id] = True
            self._emeter_failures.pop(device_id, None)
            self._emeter_skip_polls.pop(device_id, None)
        elif self._emeter_support.get(device_id):
            # Previously worked: keep the entity, report unknown this cycle.
            device.emeter_supported = True
        else:
            # An initial cloud failure does not establish lack of support.
            # Retry on the next poll, then every 2, 4 or 8 polls until successful.
            failures = min(self._emeter_failures.get(device_id, 0) + 1, 4)
            self._emeter_failures[device_id] = failures
            self._emeter_skip_polls[device_id] = 2 ** (failures - 1) - 1

    def _fire_presence_events(self, devices: dict[str, CloudDevice]) -> None:
        """Fire events when devices join or drop off the TP-Link cloud."""
        for device_id, device in devices.items():
            previous = (self.data or {}).get(device_id)
            before = previous.last_known_online if previous else None
            current = device.connectivity
            device.last_known_online = before if current is None else current
            if current is None or before is None or before == current:
                continue
            event = EVENT_DEVICE_ONLINE if current else EVENT_DEVICE_OFFLINE
            self.hass.bus.async_fire(
                event,
                {
                    "device_id": device_id,
                    "alias": device.alias,
                    "model": device.model,
                    "cloud_type": device.info.get("cloud_type"),
                },
            )
            _LOGGER.info(
                "%s (%s) went %s on the TP-Link cloud",
                device.alias,
                device.model,
                "online" if current else "offline",
            )

    def _persist_refresh_tokens(self) -> None:
        """Keep rotated refresh tokens and regional hosts in the config entry."""
        updates: dict[str, Any] = {}
        stored = self.entry.data
        current = {
            CONF_KASA_REFRESH_TOKEN: self.bridge.kasa.refresh_token,
            CONF_TAPO_REFRESH_TOKEN: self.bridge.tapo.refresh_token,
            CONF_KASA_HOST: self.bridge.kasa.host,
            CONF_TAPO_HOST: self.bridge.tapo.host,
        }
        for key, value in current.items():
            if value and value != stored.get(key):
                updates[key] = value
        if updates:
            self.hass.config_entries.async_update_entry(
                self.entry, data={**stored, **updates}
            )

    async def async_send_command(
        self, device_id: str, request_data: dict[str, Any]
    ) -> dict[str, Any] | None:
        """Send a command to a device and schedule a state refresh."""
        device = (self.data or {}).get(device_id)
        if device is None:
            raise UpdateFailed(f"Unknown device {device_id}")
        if not self.last_update_success or not device.online or device.sysinfo is None:
            raise UpdateFailed("Device has no current state")
        try:
            if device.via_thing:
                return await self.bridge.async_smart_request(
                    device.info, _smart_command(request_data)
                )
            response = await self.bridge.async_device_request(
                device.info, request_data
            )
        except (TPLinkAuthError, TPLinkMFARequiredError) as err:
            raise ConfigEntryAuthFailed(str(err)) from err
        return response
