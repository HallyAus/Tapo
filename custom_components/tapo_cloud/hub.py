"""Read-only KH100 child discovery and KE100 measurements."""

from __future__ import annotations

import base64
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from .const import base_model
from .regional import valid_thing_id


def is_kh100(info: dict[str, Any]) -> bool:
    """Only query the supported Kasa hub model."""
    model = info.get("deviceModel")
    return (
        info.get("deviceType") == "SMART.KASAHUB"
        and isinstance(model, str)
        and base_model(model) == "KH100"
    )


@dataclass(frozen=True)
class Valve:
    """One KE100 observation, without parent routing or control data."""

    name: str
    online: bool
    temperature: float | None
    battery: int | None


def _name(encoded: object, child_id: str) -> str:
    if isinstance(encoded, str) and len(encoded) <= 256:
        try:
            name = base64.b64decode(encoded, validate=True).decode().strip()
        except ValueError:
            pass
        else:
            if name and name.isprintable():
                return name
    return f"KE100 {child_id[-6:]}"


def _temperature(row: dict[str, Any]) -> float | None:
    value = row.get("current_temp")
    if type(value) not in (float, int) or not -500 <= value <= 500:
        return None
    unit = row.get("temp_unit")
    if unit == "fahrenheit":
        value = (value - 32) / 1.8
    elif unit != "celsius":
        return None
    # Discard invalid measurements and sentinel values.
    return float(value) if -100 <= value <= 100 else None


async def read_valves(
    parent: str, fetch: Callable[[dict[str, Any]], Awaitable[dict[str, Any]]]
) -> dict[str, Valve] | None:
    """Collect a bounded, complete snapshot. A failed page invalidates the poll."""
    valves: dict[str, Valve] = {}
    start = 0
    expected_total: int | None = None
    for _ in range(8):
        page = await fetch(
            {"method": "get_child_device_list", "params": {"start_index": start}}
        )
        if not isinstance(page, dict):
            return None
        rows = page.get("child_device_list")
        if not isinstance(rows, list):
            return None
        index = page.get("start_index", start)
        end = start + len(rows)
        total = page.get("sum", end)
        if start == 0:
            expected_total = total
        elif "sum" not in page or total != expected_total:
            return None
        if (
            type(index) is not int
            or index != start
            or type(total) is not int
            or not end <= total <= 128
        ):
            return None
        for row in rows:
            if not isinstance(row, dict):
                continue
            child_id = row.get("device_id")
            if (
                not valid_thing_id(child_id)
                or child_id == parent
                or row.get("parent_device_id", parent) != parent
                or row.get("model") != "KE100"
                or row.get("type", "SMART.KASAENERGY") != "SMART.KASAENERGY"
                or child_id in valves
            ):
                continue
            battery = row.get("battery_percentage")
            valves[child_id] = Valve(
                name=_name(row.get("nickname"), child_id),
                online=row.get("status") == "online",
                temperature=_temperature(row),
                battery=battery
                if type(battery) is int and 0 <= battery <= 100
                else None,
            )
        if end == total:
            return valves
        if not rows:
            break
        start = end
    return None
