"""Replay the device mixes from issues #1 and #6 with synthetic HTTP replies."""

import json
from unittest.mock import AsyncMock, MagicMock

import pytest
from homeassistant.helpers.update_coordinator import UpdateFailed

from custom_components.tapo_cloud.api import PATH_SERVICE_URL, TPLinkCloudBridge
from custom_components.tapo_cloud.coordinator import TapoCloudCoordinator
from custom_components.tapo_cloud.light import TapoCloudLight
from custom_components.tapo_cloud.regional import IOT_SERVICE
from custom_components.tapo_cloud.switch import TapoCloudSwitch


def reply(body):
    context = MagicMock()
    response = context.__aenter__.return_value
    response.status = 200
    response.json = AsyncMock(return_value=body)
    return context


def account(models, region, failed_cloud):
    """One rejected device list, one partial inventory and a regional directory."""
    server = f"https://{region}-app-server.iot.i.tplinkcloud.com"
    session = MagicMock()
    co = MagicMock()
    co.entry.options = {"local_probe": False}
    co.last_update_success = True
    co.data = None
    co.bridge = TPLinkCloudBridge(session, None, "", "", "fixture")
    co.bridge.kasa.token = "kasa"
    co.bridge.tapo.token = "tapo"
    co.async_send_command = TapoCloudCoordinator.async_send_command.__get__(co)
    co.async_request_refresh = AsyncMock()
    co._async_fetch_emeter = AsyncMock()
    devices = []
    things = []
    for key, (model, kind) in models.items():
        smart = kind.startswith("SMART.")
        devices.append(
            {
                "deviceId": key,
                "deviceType": kind,
                "deviceModel": model,
                "status": 0 if smart else 1,
                "appServerUrl": f"https://n-{region}-wap.tplinkcloud.com",
            }
        )
        if smart:
            things.append({"thingName": key, "deviceType": kind, "status": 1})
    session.get.return_value = reply({"data": things, "total": len(things)})
    overrides = {}

    def post(url, **kw):
        assert not kw["allow_redirects"]
        if url.endswith(PATH_SERVICE_URL):
            return reply(
                {"error_code": 0, "result": {"serviceUrls": {IOT_SERVICE: server}}}
            )
        if url.endswith("/services-sync"):
            key = url.split("/")[-2]
            assert url == f"{server}/v1/things/{key}/services-sync"
            assert kw["headers"]["Authorization"] == "ut|tapo"
            request = kw["json"]["inputParams"]["requestData"]
            assert request["params"]["requests"] == [{"method": "get_device_info"}]
            info = {"device_id": key, "device_on": key != "bulb1"}
            if models[key][1] == "SMART.TAPOBULB":
                info["brightness"] = 55
            item = {"method": "get_device_info", "error_code": 0, "result": info}
            item.update(overrides.get(key, {}))
            data = {"error_code": 0, "result": {"responses": [item]}}
            return reply({"outputParams": {"responseData": data}})
        body = json.loads(kw["data"])
        if body.get("method") == "getDeviceList" or url.endswith(
            "/getDeviceListByPage"
        ):
            if kw["params"]["token"] == failed_cloud:
                return reply({"error_code": -20104})
            return reply({"error_code": 0, "result": {"deviceList": devices}})
        payload = body.get("params", body)
        assert models[payload["deviceId"]][0] == "HS210(US)"
        assert json.loads(payload["requestData"]) == {"system": {"get_sysinfo": None}}
        data = {"system": {"get_sysinfo": {"relay_state": 1, "err_code": 0}}}
        return reply({"error_code": 0, "result": {"responseData": json.dumps(data)}})

    session.post.side_effect = post
    return co, session, overrides


async def test_issue_1_five_status_zero_devices():
    models = {
        "bulb1": ("L510E", "SMART.TAPOBULB"),
        "bulb2": ("L510E", "SMART.TAPOBULB"),
        "bulb3": ("L530E", "SMART.TAPOBULB"),
        "bulb4": ("L535B", "SMART.TAPOBULB"),
        "plug": ("P100", "SMART.TAPOPLUG"),
    }
    co, session, _ = account(models, "aps1", "tapo")
    co.data = await TapoCloudCoordinator._async_update_data(co)
    session.get.assert_called_once()
    assert co.data.keys() == models.keys()
    for key, device in co.data.items():
        assert device.via_thing and device.online and device.info["status"] == 0
        entity = (TapoCloudSwitch if key == "plug" else TapoCloudLight)(co, key)
        assert entity.available and entity.is_on == (key != "bulb1")


@pytest.mark.parametrize(
    "bad_reply",
    [
        {"error_code": -20571},
        {"method": "set_device_info"},
        {"result": {"device_id": "other", "device_on": True}},
        {"result": {"device_on": "false"}},
    ],
)
async def test_issue_6_hs200_must_answer_without_disrupting_hs210s(bad_reply):
    models = {
        "wall": ("HS200(US)", "SMART.KASASWITCH"),
        "hall": ("HS210(US)", "IOT.SMARTPLUGSWITCH"),
        "stairs": ("HS210(US)", "IOT.SMARTPLUGSWITCH"),
    }
    co, session, overrides = account(models, "use1", "kasa")
    co.data = await TapoCloudCoordinator._async_update_data(co)
    wall = TapoCloudSwitch(co, "wall")
    assert wall.available and wall.is_on and wall.device.via_thing

    overrides["wall"] = bad_reply
    co.data = await TapoCloudCoordinator._async_update_data(co)
    assert not wall.available and wall.device.sysinfo is None
    calls = session.post.call_count
    with pytest.raises(UpdateFailed):
        await wall.async_turn_on()
    assert session.post.call_count == calls
    for key in ("hall", "stairs"):
        switch = TapoCloudSwitch(co, key)
        assert switch.available and switch.is_on and not switch.device.via_thing
