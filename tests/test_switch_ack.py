"""Exercise real switch commands with a simulated cloud and no network."""

import json
from unittest.mock import AsyncMock, MagicMock

import pytest
from homeassistant.helpers.update_coordinator import UpdateFailed

from custom_components.tapo_cloud.api import (
    ERR_TOKEN_EXPIRED,
    TPLinkCloudBridge,
    TPLinkCloudError,
    TPLinkTokenExpiredError,
)
from custom_components.tapo_cloud.coordinator import (
    EMETER_REQUEST,
    SYSINFO_REQUEST,
    CloudDevice,
    TapoCloudCoordinator,
)
from custom_components.tapo_cloud.switch import TapoCloudChildSwitch, TapoCloudSwitch


def envelope(reply):
    return {"error_code": 0, "result": {"responseData": reply}}


def relay(code):
    return {"system": {"set_relay_state": {"err_code": code}}}


@pytest.fixture(params=["plug", "outlet"])
def switch(request):
    child = request.param == "outlet"
    co = MagicMock()
    co.last_update_success = True
    co.async_request_refresh = AsyncMock()
    co.async_send_command = TapoCloudCoordinator.async_send_command.__get__(co)
    co.bridge = TPLinkCloudBridge(None, None, "user", "password", "term")
    co.bridge.kasa.token = "token"
    co.bridge.kasa._post = AsyncMock()
    co.data = {
        "plug": CloudDevice(
            info={"deviceId": "plug", "status": 1},
            sysinfo={"children": [{"id": "outlet", "state": 0}]}
            if child
            else {"relay_state": 0},
        )
    }
    entity = (
        TapoCloudChildSwitch(co, "plug", "outlet")
        if child
        else TapoCloudSwitch(co, "plug")
    )
    entity.async_write_ha_state = MagicMock()
    return entity


@pytest.mark.parametrize(
    "reply",
    [
        relay(-1),
        json.dumps(relay(-2)),
        relay(False),
        relay("0"),
        relay(None),
        {"error_code": -1, **relay(0)},
        {"system": {"err_code": -1, "set_relay_state": {"err_code": 0}}},
        {"system": {"set_relay_state": {}}},
        {"system": {"set_relay_state": []}},
        {"system": None},
        {},
        None,
        "[]",
        "PRIVATE invalid JSON",
    ],
)
async def test_failed_relay_never_changes_switch_state(switch, reply):
    post = switch.coordinator.bridge.kasa._post
    post.return_value = envelope(reply)
    with pytest.raises(TPLinkCloudError) as failure:
        await switch.async_turn_on()
    assert "PRIVATE" not in str(failure.value)
    assert switch.is_on is False
    switch.async_write_ha_state.assert_not_called()
    switch.coordinator.async_request_refresh.assert_not_awaited()
    post.assert_awaited_once()


async def test_malformed_cloud_status_is_not_a_success(switch):
    post = switch.coordinator.bridge.kasa._post
    post.return_value = {**envelope(relay(0)), "error_code": False}
    with pytest.raises(TPLinkCloudError):
        await switch.async_turn_on()
    assert switch.is_on is False
    switch.async_write_ha_state.assert_not_called()
    post.assert_awaited_once()


async def test_confirmed_relay_updates_only_requested_outlet(switch):
    post = switch.coordinator.bridge.kasa._post
    post.side_effect = [envelope(json.dumps(relay(0))), envelope(relay(0))]
    await switch.async_turn_on()
    assert switch.is_on is True
    await switch.async_turn_off()
    assert switch.is_on is False
    assert switch.async_write_ha_state.call_count == 2
    assert switch.coordinator.async_request_refresh.await_count == 2
    assert post.await_count == 2
    for call, state in zip(post.await_args_list, (1, 0), strict=True):
        payload = json.loads(call.args[2]["params"]["requestData"])
        expected = {"system": {"set_relay_state": {"state": state}}}
        if isinstance(switch, TapoCloudChildSwitch):
            expected["context"] = {"child_ids": ["outlet"]}
        assert payload == expected


async def test_expired_relay_write_is_not_replayed(switch):
    kasa = switch.coordinator.bridge.kasa
    kasa._post.return_value = {"error_code": ERR_TOKEN_EXPIRED}
    with pytest.raises(TPLinkTokenExpiredError):
        await switch.async_turn_on()
    kasa._post.assert_awaited_once()
    assert kasa.token is None
    assert switch.is_on is False
    switch.async_write_ha_state.assert_not_called()


@pytest.mark.parametrize("read", [SYSINFO_REQUEST, EMETER_REQUEST])
async def test_legacy_poll_still_retries_expired_session(read):
    bridge = TPLinkCloudBridge(None, None, "user", "password", "term")
    bridge.kasa.token = "old"
    bridge.kasa.refresh_token = "refresh"
    bridge.kasa._post = AsyncMock(
        side_effect=[
            {"error_code": ERR_TOKEN_EXPIRED},
            {"error_code": 0, "result": {"token": "new"}},
            envelope({"ok": True}),
        ]
    )
    assert await bridge.async_device_request({"deviceId": "plug"}, read) == {"ok": True}
    assert bridge.kasa.token == "new"


async def test_smart_switch_accepts_empty_validated_payload():
    co = MagicMock()
    co.last_update_success = True
    co.async_send_command = TapoCloudCoordinator.async_send_command.__get__(co)
    co.async_request_refresh = AsyncMock()
    co.data = {
        "plug": CloudDevice(
            info={"deviceId": "plug", "status": 0},
            sysinfo={"relay_state": 0},
            via_thing=True,
        )
    }
    co.bridge.async_smart_request = AsyncMock(return_value={})
    entity = TapoCloudSwitch(co, "plug")
    entity.async_write_ha_state = MagicMock()
    await entity.async_turn_on()
    assert entity.is_on is True
    co.bridge.async_smart_request.assert_awaited_once_with(
        co.data["plug"].info,
        {"method": "set_device_info", "params": {"device_on": True}},
    )
    co.bridge.async_device_request.assert_not_called()


@pytest.mark.parametrize(
    "item,accepted",
    [
        ({"error_code": -1}, False),
        ({"error_code": 0, "err_code": -1}, False),
        ({"error_code": 0, "result": {"error_code": -1}}, False),
        ({"error_code": 0, "method": "get_device_info"}, False),
        ({"error_code": 0, "method": "set_device_info"}, True),
        ({"error_code": 0, "result": {}}, True),
    ],
)
async def test_smart_switch_requires_valid_write_ack(item, accepted):
    session = MagicMock()
    response = session.post.return_value.__aenter__.return_value
    response.status = 200
    response.json = AsyncMock(
        return_value={
            "outputParams": {"responseData": {"result": {"responses": [item]}}}
        }
    )
    co = MagicMock()
    co.last_update_success = True
    co.async_send_command = TapoCloudCoordinator.async_send_command.__get__(co)
    co.async_request_refresh = AsyncMock()
    co.bridge = TPLinkCloudBridge(session, None, "user", "password", "term")
    co.bridge.tapo.token = "fixture"
    co.data = {
        "plug": CloudDevice(
            info={
                "deviceId": "plug",
                "status": 0,
                "appServerUrlV2": "https://use1-app-server.iot.i.tplinkcloud.com",
            },
            sysinfo={"relay_state": 1},
            via_thing=True,
        )
    }
    entity = TapoCloudSwitch(co, "plug")
    entity.async_write_ha_state = MagicMock()
    if accepted:
        await entity.async_turn_off()
        assert entity.is_on is False
        entity.async_write_ha_state.assert_called_once()
        co.async_request_refresh.assert_awaited_once()
    else:
        with pytest.raises(TPLinkCloudError):
            await entity.async_turn_off()
        assert entity.is_on is True
        entity.async_write_ha_state.assert_not_called()
        co.async_request_refresh.assert_not_awaited()
    session.post.assert_called_once()


async def test_stale_switch_cannot_command_a_changed_strip(switch):
    post = switch.coordinator.bridge.kasa._post
    post.return_value = envelope(relay(0))
    switch.device.sysinfo = {"children": [{"id": "other", "state": 0}]}
    with pytest.raises(UpdateFailed):
        await switch.async_turn_on()
    post.assert_not_awaited()
    switch.async_write_ha_state.assert_not_called()
    assert switch.device.sysinfo == {"children": [{"id": "other", "state": 0}]}


@pytest.mark.parametrize("key", ["err_code", "error_code"])
async def test_wrapper_rejection_overrides_relay_ack(switch, key):
    reply = envelope(relay(0))
    reply["result"][key] = -1
    post = switch.coordinator.bridge.kasa._post
    post.return_value = reply
    with pytest.raises(TPLinkCloudError):
        await switch.async_turn_on()
    assert switch.is_on is False
    switch.async_write_ha_state.assert_not_called()
    post.assert_awaited_once()


async def test_late_ack_does_not_overwrite_new_snapshot(switch):
    async def refresh_during_command(*args):
        switch.coordinator.data["plug"] = CloudDevice(
            info={"deviceId": "plug", "status": 1},
            sysinfo={"relay_state": 0, "children": [{"id": "outlet", "state": 0}]},
        )
        return envelope(relay(0))

    switch.coordinator.bridge.kasa._post.side_effect = refresh_during_command
    await switch.async_turn_on()
    assert switch.is_on is False
    switch.async_write_ha_state.assert_not_called()
    switch.coordinator.async_request_refresh.assert_awaited_once()
