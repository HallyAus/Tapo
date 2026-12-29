"""Offline integration coverage for regional discovery and SMART control."""

import json
from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components.tapo_cloud.api import TPLinkCloudBridge, TPLinkCloudError
from custom_components.tapo_cloud.coordinator import TapoCloudCoordinator
from custom_components.tapo_cloud.light import TapoCloudLight
from custom_components.tapo_cloud.regional import IOT_SERVICE

ACCOUNT = "https://use1-app-server.iot.i.tplinkcloud.com"
REGION = "https://euw1-app-server.iot.i.tplinknbu.com"
BULB = {
    "deviceId": "bulb",
    "deviceType": "SMART.TAPOBULB",
    "deviceModel": "L530E",
    "status": 0,
    "appServerUrl": "https://n-euw1-wap-gw.tplinkcloud.com",
    "appServerUrlV2": "https://n-euw1-wap-gw.i.tplinkcloud.com",
}


def response(payload, status=200):
    context = MagicMock()
    context.__aenter__.return_value.status = status
    context.__aenter__.return_value.json = AsyncMock(return_value=payload)
    return context


def directory(server=ACCOUNT):
    return response({"error_code": 0, "result": {"serviceUrls": {IOT_SERVICE: server}}})


def service(state):
    item = {"error_code": 0, "result": state}
    return response(
        {"outputParams": {"responseData": {"result": {"responses": [item]}}}}
    )


@pytest.fixture
def co():
    c = MagicMock()
    c.data = None
    c.last_update_success = True
    c.entry.options = {"local_probe": False}
    c.bridge = TPLinkCloudBridge(MagicMock(), MagicMock(), "user", "password", "term")
    c.bridge.kasa.token = "kasa"
    c.bridge.tapo.token = "tapo"
    c.bridge.kasa.async_get_device_list = AsyncMock(return_value=[BULB])
    c.bridge.tapo.async_get_device_list = AsyncMock(
        side_effect=TPLinkCloudError("list failed")
    )
    c.async_send_command = TapoCloudCoordinator.async_send_command.__get__(c)
    c.async_request_refresh = AsyncMock()
    return c


async def poll(co):
    co.data = await TapoCloudCoordinator._async_update_data(co)
    return co.data["bulb"]


@pytest.mark.parametrize("kind", [1, ["SMART.TAPOBULB"], {"name": "SMART.TAPOBULB"}])
async def test_malformed_type_does_not_interrupt_a_healthy_bulb(co, kind):
    co.bridge.kasa.async_get_device_list.return_value = [
        dict(BULB, deviceId="malformed", deviceType=kind),
        dict(BULB, appServerUrlV2=REGION),
    ]
    http = co.bridge.tapo._session
    http.post.return_value = service({"device_on": False})
    assert (await poll(co)).via_thing
    assert co.data["malformed"].device_type == ""
    assert not co.data["malformed"].online
    http.get.assert_not_called()
    assert http.post.call_count == 1
    assert http.post.call_args.args == (REGION + "/v1/things/bulb/services-sync",)


async def test_gateway_only_listing_resolves_cross_region_and_confirms_light(co):
    cloud = co.bridge.tapo
    http = cloud._session
    http.post.side_effect = [
        directory(),
        service({"device_on": False, "brightness": 25}),
        service({}),
        service({"device_on": True, "brightness": 80}),
    ]
    http.get.return_value = response(
        {
            "data": [
                {"thingName": "different", "model": "L530E"},
                {"thingName": "bulb", "appServerUrlV2": REGION},
            ]
        }
    )
    bulb = await poll(co)
    light = TapoCloudLight(co, "bulb")
    assert bulb.connectivity and light.available and not light.is_on
    assert (
        bulb.info["status"] == 0 and bulb.info["appServerUrl"] == BULB["appServerUrl"]
    )
    first = http.post.call_args_list[0]
    assert first.args == (cloud.host + "/api/v2/common/getAppServiceUrl",)
    assert json.loads(first.kwargs["data"]) == {"serviceIds": [IOT_SERVICE]}
    assert first.kwargs["params"]["token"] == "tapo"
    assert first.kwargs["allow_redirects"] is False
    await light.async_turn_on(brightness=204)
    assert (await poll(co)).online and light.is_on and light.brightness == 204
    assert http.get.call_count == 1
    assert http.get.call_args.args == (ACCOUNT + "/v2/things",)
    assert http.get.call_args.kwargs["allow_redirects"] is False
    for call in [http.get.call_args, *http.post.call_args_list[1:]]:
        assert call.kwargs["headers"]["Authorization"] == "ut|tapo"
        assert call.kwargs["ssl"] is cloud._ssl and not call.kwargs["allow_redirects"]
    for call in http.post.call_args_list[1:]:
        assert call.args == (REGION + "/v1/things/bulb/services-sync",)
    (command,) = http.post.call_args_list[2].kwargs["json"]["inputParams"][
        "requestData"
    ]["params"]["requests"]
    assert command == {
        "method": "set_device_info",
        "params": {"device_on": True, "brightness": 80},
    }


@pytest.mark.parametrize(
    "url",
    [
        "http://euw1-app-server.iot.i.tplinknbu.com",
        REGION + ".example.org",
        REGION + "/extra",
        REGION + "?x",
        REGION + ":443",
        "https://example.org",
        "https://user@euw1-app-server.iot.i.tplinknbu.com",
        None,
    ],
)
async def test_directory_cannot_redirect_credentials(co, url):
    http = co.bridge.tapo._session
    http.post.return_value = directory(url)
    for _ in range(2):
        bulb = await poll(co)
        assert not bulb.online and bulb.smart_error == "directory_failed"
    http.get.assert_not_called()
    assert http.post.call_count == 1


@pytest.mark.parametrize(
    "row",
    [
        {"thingName": "other", "model": "L530E"},
        {"thingName": "bulb", "appServerUrlV2": "https://example.org"},
        {"thingName": "bulb", "deviceType": "SMART.IPCAMERA"},
        {"thingName": ["bulb"]},
    ],
)
async def test_never_select_wrong_thing(co, row):
    http = co.bridge.tapo._session
    http.post.return_value = directory()
    http.get.return_value = response({"data": [row]})
    bulb = await poll(co)
    assert not bulb.online and bulb.smart_error == "no_matching_thing"
    assert http.post.call_count == 1


async def test_inventory_on_later_page_and_account_default(co):
    http = co.bridge.tapo._session
    http.post.side_effect = [directory(), service({"device_on": False})]
    http.get.side_effect = [
        response({"data": [{"thingName": "unrelated"}] * 100, "total": 101}),
        response({"data": [{"thingName": "bulb"}], "total": 101}),
    ]
    assert (await poll(co)).online
    assert http.get.call_args.kwargs["params"]["page"] == 1
    assert http.post.call_args.args == (ACCOUNT + "/v1/things/bulb/services-sync",)


async def test_inventory_redirect_is_rejected_without_following(co):
    http = co.bridge.tapo._session
    http.post.return_value = directory()
    http.get.return_value = response({}, 302)
    bulb = await poll(co)
    assert not bulb.online and bulb.smart_error_code == 302
    assert http.get.call_count == http.post.call_count == 1


async def test_no_discovery_if_tapo_login_failed(co):
    co.bridge.tapo.token = None
    co.bridge.tapo.async_login = AsyncMock(side_effect=TPLinkCloudError("failed"))
    bulb = await poll(co)
    assert not bulb.online and bulb.smart_error == "no_tapo_session"
    co.bridge.tapo._session.get.assert_not_called()
    co.bridge.tapo._session.post.assert_not_called()


@pytest.mark.parametrize(
    "origin,device_id", [(REGION, "../other"), ("https://example.org", "bulb")]
)
async def test_internal_request_revalidates_server_and_id(co, origin, device_id):
    cloud = co.bridge.tapo
    with pytest.raises(TPLinkCloudError):
        await cloud.async_thing_service(
            origin, device_id, {"method": "get_device_info"}
        )
    cloud._session.post.assert_not_called()
