"""Offline checks for outbound credential handling and error redaction."""

import ssl
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
import pytest

from custom_components import tapo_cloud
from custom_components.tapo_cloud.api import (
    ERR_WRONG_CREDENTIALS,
    KASA_HOST,
    PATH_LOGIN,
    PATH_MFA_LOGIN,
    PATH_REFRESH,
    PATH_SERVICE_URL,
    TAPO_HOST,
    TPLinkCloud,
    TPLinkCloudError,
    build_ssl_context,
    wap_origin,
)
from custom_components.tapo_cloud.const import DOMAIN

REGIONAL = "https://n-euw1-wap-gw.i.tplinkcloud.com"
IOT = "https://euw1-app-server.iot.i.tplinknbu.com"


@pytest.fixture
def cloud():
    session = MagicMock()
    response = session.post.return_value.__aenter__.return_value
    response.status = 200
    response.json = AsyncMock(return_value={"error_code": 0, "result": {}})
    client = TPLinkCloud(session, MagicMock(), "tapo", "terminal")
    client.token = "PRIVATE"
    client.refresh_token = "PRIVATE"
    return client, response


@pytest.mark.parametrize(
    "url",
    [
        KASA_HOST,
        TAPO_HOST,
        REGIONAL,
        "https://n-use1-wap.tplinkcloud.com",
        "https://eu-wap.tplinkcloud.com",
    ],
)
async def test_signed_request_uses_verified_origin_without_redirects(cloud, url):
    client, _ = cloud
    assert wap_origin(url + "/") == url
    await client._post(url + "/", PATH_LOGIN, {}, with_token=False)
    args, kwargs = client._session.post.call_args
    assert args == (url + PATH_LOGIN,)
    assert kwargs["ssl"] is client._ssl
    assert kwargs["allow_redirects"] is False
    assert "token" not in kwargs["params"]


def test_private_ca_does_not_disable_tls_verification():
    context = build_ssl_context()
    assert context.check_hostname and context.verify_mode == ssl.CERT_REQUIRED


@pytest.mark.parametrize(
    "url",
    [
        None,
        {},
        "http://n-wap.tplinkcloud.com",
        "https://user@n-wap.tplinkcloud.com",
        "https://other.tplinkcloud.com",
        "https://127.0.0.1",
        TAPO_HOST + ".example.org",
        TAPO_HOST + "@example.org",
        TAPO_HOST + ":443",
        TAPO_HOST + "/path",
        TAPO_HOST + "//",
        TAPO_HOST + "?token=PRIVATE",
        TAPO_HOST + "#fragment",
        TAPO_HOST + "\n",
        IOT + ".example.org",
    ],
)
async def test_invalid_endpoints_rejected_before_transport(cloud, url):
    client, _ = cloud
    assert wap_origin(url) is None
    with pytest.raises(TPLinkCloudError):
        await client.async_passthrough(url, "device", {"system": {"get_sysinfo": None}})
    with pytest.raises(TPLinkCloudError):
        await client._post(url, PATH_LOGIN, {}, with_token=False)
    client._session.post.assert_not_called()


async def test_regional_iot_server_is_only_for_device_traffic(cloud):
    client, _ = cloud
    for path in (PATH_LOGIN, PATH_MFA_LOGIN, PATH_REFRESH, PATH_SERVICE_URL, "/"):
        with pytest.raises(TPLinkCloudError):
            await client._post(IOT, path, {"method": "getDeviceList"})
    client._session.post.assert_not_called()
    await client.async_passthrough(IOT, "device", {"system": {"get_sysinfo": None}})
    client._session.post.assert_called_once()
    assert client._session.post.call_args.kwargs["allow_redirects"] is False


async def test_signed_directory_uses_a_fixed_wap_path(cloud):
    client, _ = cloud
    with pytest.raises(TPLinkCloudError):
        await client._post(TAPO_HOST, "@example.org/path", {})
    client._session.post.assert_not_called()
    await client._post(TAPO_HOST, PATH_SERVICE_URL, {"serviceIds": []})
    assert client._session.post.call_args.args == (TAPO_HOST + PATH_SERVICE_URL,)


@pytest.mark.parametrize("target", ["https://example.org", IOT, REGIONAL + ":443"])
async def test_invalid_account_redirect_stops_before_sending_password(cloud, target):
    client, response = cloud
    response.json.return_value = {"error_code": 0, "result": {"appServerUrl": target}}
    with pytest.raises(TPLinkCloudError):
        await client.async_login("user", "PRIVATE")
    assert client.host == TAPO_HOST
    client._session.post.assert_called_once()
    assert "PRIVATE" not in repr(client._session.post.call_args)


@pytest.mark.parametrize(
    "cloud_type, v2, expected",
    [
        ("tapo", REGIONAL + "/", REGIONAL),
        ("kasa", REGIONAL, KASA_HOST),
        ("tapo", IOT, KASA_HOST),
        ("tapo", REGIONAL + ".example.org", KASA_HOST),
    ],
)
async def test_only_tapo_prefers_a_verified_v2_account_server(
    cloud, cloud_type, v2, expected
):
    fixture, response = cloud
    client = TPLinkCloud(fixture._session, fixture._ssl, cloud_type, "terminal")
    response.json.side_effect = [
        {
            "error_code": 0,
            "result": {"appServerUrl": KASA_HOST, "appServerUrlV2": v2},
        },
        {"error_code": 0, "result": {"token": "issued"}},
    ]
    await client.async_login("user", "PRIVATE")
    assert client.host == expected
    assert client._session.post.call_args.args == (expected + PATH_LOGIN,)


async def test_stored_hosts_are_checked_before_first_refresh():
    hass = MagicMock()
    hass.data = {DOMAIN: {"ssl_context": MagicMock()}}
    hass.config_entries.async_forward_entry_setups = AsyncMock()
    entry = MagicMock()
    entry.data = {
        "username": "user",
        "password": "password",
        "term_id": "terminal",
        "kasa_host": "https://example.org",
        "tapo_host": REGIONAL + "/",
    }
    entry.options = {}
    with (
        patch.object(tapo_cloud, "async_get_clientsession"),
        patch.object(tapo_cloud, "TapoCloudCoordinator") as coordinator,
    ):
        coordinator.return_value.async_config_entry_first_refresh = AsyncMock()
        await tapo_cloud.async_setup_entry(hass, entry)
    bridge = coordinator.call_args.args[2]
    assert bridge.kasa.host == KASA_HOST
    assert bridge.tapo.host == REGIONAL


async def test_http_redirect_does_not_forward_credentials_or_expose_reason(cloud):
    client, response = cloud
    response.status = 307
    response.reason = "PRIVATE"
    with pytest.raises(TPLinkCloudError) as failure:
        await client.async_refresh_login()
    assert failure.value.error_code == 307
    assert "PRIVATE" not in str(failure.value)
    client._session.post.assert_called_once()
    assert client._session.post.call_args.kwargs["allow_redirects"] is False


async def test_transport_errors_suppress_original_request_details(cloud):
    client, _ = cloud
    client._session.post.side_effect = aiohttp.ClientError("PRIVATE")
    with pytest.raises(TPLinkCloudError) as failure:
        await client.async_refresh_login()
    assert "PRIVATE" not in str(failure.value)
    assert failure.value.__suppress_context__


@pytest.mark.parametrize("code", [ERR_WRONG_CREDENTIALS, -9999, "PRIVATE", True])
async def test_cloud_errors_use_local_labels_and_integer_codes_only(cloud, code):
    client, response = cloud
    response.json.return_value = {"error_code": code, "msg": "PRIVATE"}
    for method, args in (
        (client.async_login, ("user", "password")),
        (client.async_verify_mfa, ("user", "password", "123456")),
        (client.async_refresh_login, ()),
        (client.async_get_device_list, ()),
        (client.async_passthrough, (TAPO_HOST, "device", {})),
    ):
        with pytest.raises(TPLinkCloudError) as failure:
            await method(*args)
        assert "PRIVATE" not in str(failure.value)
        assert failure.value.error_code == (code if type(code) is int else None)
