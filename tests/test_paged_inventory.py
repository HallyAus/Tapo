"""Test paged cloud inventory and KH100 routing with synthetic replies."""

import json
from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components.tapo_cloud.api import (
    ERR_TOKEN_EXPIRED,
    PATH_LIST_PAGE,
    TPLinkCloudBridge,
    TPLinkCloudError,
    TPLinkTokenExpiredError,
)
from custom_components.tapo_cloud.coordinator import TapoCloudCoordinator
from custom_components.tapo_cloud.regional import IOT_SERVICE


def page(*records, **fields):
    return {"error_code": 0, "result": {"deviceList": list(records), **fields}}


@pytest.fixture
def cloud():
    client = TPLinkCloudBridge(None, None, "user", "unused", "term").tapo
    client.token = "session"
    client._post = AsyncMock()
    return client


@pytest.mark.parametrize("code", [-20103, -20104])
async def test_rejected_legacy_request_switches_to_complete_paged_inventory(
    cloud, code
):
    a, b = {"deviceId": "a"}, {"deviceId": "b"}
    cloud._post.side_effect = [
        {"error_code": code},
        page(a, totalNum=2),
        page(b, totalNum=2),
        page(a, b),
    ]
    assert await cloud.async_get_device_list() == [a, b]
    assert await cloud.async_get_device_list() == [a, b]
    calls = cloud._post.await_args_list
    assert calls[0].args == (cloud.host, "/", {"method": "getDeviceList"})
    assert len(calls) == 4
    for call, index in zip(calls[1:], [0, 1, 0], strict=True):
        host, path, body = call.args
        assert host == cloud.host and path == PATH_LIST_PAGE
        assert body["index"] == index and body["limit"] == 20
        assert {"SMART.TAPOBULB", "SMART.KASASWITCH", "SMART.KASAHUB"} <= set(
            body["deviceTypeList"]
        )


@pytest.mark.parametrize(
    "last",
    [
        page(total=3),
        page({"deviceId": "a"}, total=3),
        {"error_code": -20104},
        {"error_code": 0, "result": {"deviceList": False}},
    ],
)
async def test_partial_or_repeated_page_must_not_replace_inventory(cloud, last):
    cloud._post.side_effect = [
        {"error_code": -20104},
        page({"deviceId": "a"}, total=3),
        last,
    ]
    with pytest.raises(TPLinkCloudError):
        await cloud.async_get_device_list()
    assert cloud._post.await_count == 3


async def test_session_expiry_never_selects_another_endpoint(cloud):
    cloud._post.return_value = {"error_code": ERR_TOKEN_EXPIRED}
    with pytest.raises(TPLinkTokenExpiredError):
        await cloud.async_get_device_list()
    cloud._post.assert_awaited_once()


def response(data):
    cm = MagicMock()
    cm.__aenter__.return_value.status = 200
    cm.__aenter__.return_value.json = AsyncMock(return_value=data)
    return cm


@pytest.mark.parametrize("status", [0, 1])
async def test_kh100_with_only_a_tapo_session_finds_child_without_local_probe(status):
    http = MagicMock()
    hub = {
        "deviceId": "hub",
        "deviceType": "SMART.KASAHUB",
        "deviceModel": "KH100(UK)",
        "status": status,
    }
    server = "https://euw1-app-server.iot.i.tplinknbu.com"
    valve = {
        "device_id": "child",
        "model": "KE100",
        "type": "SMART.KASAENERGY",
        "status": "online",
        "temp_unit": "celsius",
        "current_temp": 20.5,
        "battery_percentage": 77,
    }
    method = "get_child_device_list"
    result = {
        "method": method,
        "error_code": 0,
        "result": {"child_device_list": [valve]},
    }
    http.post.side_effect = [
        response({"error_code": -20104}),
        response(page(hub)),
        response({"error_code": 0, "result": {"serviceUrls": {IOT_SERVICE: server}}}),
        response(
            {"outputParams": {"responseData": {"result": {"responses": [result]}}}}
        ),
    ]
    http.get.return_value = response(
        {"data": [{"thingName": "hub", "deviceType": "SMART.KASAHUB"}]}
    )
    co = MagicMock()
    co.data = None
    co.entry.options = {"local_probe": False}
    co.bridge = TPLinkCloudBridge(http, MagicMock(), "user", "unused", "term")
    co.bridge.kasa.async_login = AsyncMock(side_effect=TPLinkCloudError("offline"))
    co.bridge.tapo.token = "fixture"
    records = await TapoCloudCoordinator._async_update_data(co)
    assert records["hub"].valves["child"].temperature == 20.5
    assert records["hub"].valves["child"].battery == 77
    assert http.post.call_count == 4 and http.get.call_count == 1
    assert json.loads(http.post.call_args_list[1].kwargs["data"])["index"] == 0
    assert http.post.call_args.args == (server + "/v1/things/hub/services-sync",)
    message = http.post.call_args.kwargs["json"]["inputParams"]["requestData"]
    assert message["params"]["requests"] == [
        {"method": method, "params": {"start_index": 0}}
    ]
    for call in [http.get.call_args, *http.post.call_args_list]:
        assert call.kwargs["allow_redirects"] is False


@pytest.mark.parametrize(
    "last",
    [
        page({"deviceId": "b"}, {"deviceId": "c"}, total=4),
        page({"deviceId": "c"}, None, total=4),
        page({"deviceId": "c"}, total=3),
        page({"deviceId": "c"}, {"deviceId": "d"}, total=4, index=0),
        page({"deviceId": "c"}, {"deviceId": "d"}),
    ],
)
async def test_ambiguous_pagination_is_an_outage(cloud, last):
    cloud._post.side_effect = [
        {"error_code": -20104},
        page({"deviceId": "a"}, {"deviceId": "b"}, total=4),
        last,
    ]
    with pytest.raises(TPLinkCloudError):
        await cloud.async_get_device_list()
    assert (
        "IOT.SMARTPLUGSWITCH"
        in cloud._post.await_args_list[1].args[2]["deviceTypeList"]
    )
