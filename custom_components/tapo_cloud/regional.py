"""Select a verified IoT origin for an existing SMART device."""

from __future__ import annotations

import re
from typing import Any

from .const import LIGHT_DEVICE_TYPES, SWITCH_DEVICE_TYPES

IOT_SERVICE = "nbu.iot-app-server.app-v2"
SMART_TYPES = {
    t for t in LIGHT_DEVICE_TYPES | SWITCH_DEVICE_TYPES if t.startswith("SMART.")
}
_REGION = re.compile(
    r"https://[a-z][a-z0-9]{1,15}-app-server[.]iot[.]i[.](?:tplinknbu|tplinkcloud)[.]com/?"
)


def regional_origin(url: object) -> str | None:
    """Only accept an exact regional HTTPS origin, without URL decorations."""
    return url.rstrip("/") if isinstance(url, str) and _REGION.fullmatch(url) else None


def valid_thing_id(value: object) -> bool:
    """The identifier must be a single, unescaped path component."""
    return isinstance(value, str) and bool(re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", value))


def account_origin(envelope: dict[str, Any]) -> str | None:
    """Parse the signed account directory without trusting adjacent services."""
    result = envelope.get("result")
    services = result.get("serviceUrls") if isinstance(result, dict) else None
    if not isinstance(services, dict):
        return None
    return regional_origin(services.get(IOT_SERVICE))


def matched_route(
    record: object, account: str, wanted: set[str]
) -> tuple[str, str] | None:
    """Match an account thing by exact ID only, never by name or model."""
    if not isinstance(record, dict):
        return None
    key = record.get("thingName")
    if not valid_thing_id(key) or key not in wanted:
        return None
    kind = record.get("deviceType")
    if kind is not None and (
        not isinstance(kind, str) or kind not in SMART_TYPES | {"SMART.KASAHUB"}
    ):
        return None
    # A device can live in a different region. Never replace a malformed
    # device-specific URL with a guess about where its token belongs.
    explicit = record.get("appServerUrlV2")
    server = regional_origin(account if explicit in (None, "") else explicit)
    return (key, server) if server else None
