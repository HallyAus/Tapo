"""HTTP throttling checks with a fake transport and monotonic clock."""

import asyncio
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
from unittest.mock import AsyncMock, MagicMock, Mock

import pytest
from homeassistant.helpers.update_coordinator import UpdateFailed

from custom_components import tapo_cloud
from custom_components.tapo_cloud.api import TPLinkCloudBridge, TPLinkRateLimited
from custom_components.tapo_cloud.const import DOMAIN
from custom_components.tapo_cloud.coordinator import TapoCloudCoordinator
from custom_components.tapo_cloud.regional import IOT_SERVICE


def _response(status, retry=None):
    context = MagicMock()
    response = context.__aenter__.return_value = Mock(status=status)
    response.headers = {"Retry-After": retry} if retry else {}
    response.json = AsyncMock(
        return_value={"error_code": 0, "result": {"deviceList": []}}
    )
    return context


def _bridge(*responses):
    session = Mock()
    session.post.side_effect = responses
    bridge = TPLinkCloudBridge(session, None, "", "", "fixture")
    return bridge, session


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "header,seconds",
    [("120", 120), (None, 60), ("bad", 60), ("-1", 60), ("0", 1), ("9999999", 86400)],
)
async def test_retry_after_gates_transport(monkeypatch, header, seconds):
    bridge, session = _bridge(_response(429, header), _response(200), _response(200))
    clock = Mock(return_value=100)
    monkeypatch.setattr(asyncio.get_running_loop(), "time", clock)
    with pytest.raises(TPLinkRateLimited) as caught:
        await bridge.kasa.async_get_device_list()
    assert caught.value.retry_after == seconds
    clock.return_value += seconds - 0.5
    with pytest.raises(TPLinkRateLimited) as caught:
        await bridge.kasa.async_get_device_list()
    assert caught.value.retry_after == 1
    assert session.post.call_count == 1
    assert await bridge.tapo.async_get_device_list() == []
    clock.return_value += 0.5
    assert await bridge.kasa.async_get_device_list() == []
    assert session.post.call_count == 3


@pytest.mark.asyncio
async def test_http_date():
    date = format_datetime(datetime.now(UTC) + timedelta(seconds=300), usegmt=True)
    bridge, _ = _bridge(_response(429, date))
    with pytest.raises(TPLinkRateLimited) as caught:
        await bridge.tapo.async_get_device_list()
    assert 298 <= caught.value.retry_after <= 300


@pytest.mark.asyncio
async def test_dual_limit_requests_earliest_retry():
    bridge, session = _bridge(_response(429, "180"), _response(429, "100"))
    bridge._async_ensure_login = AsyncMock()
    coordinator = MagicMock(bridge=bridge)
    coordinator.entry.options = {"local_probe": False}
    for _ in range(2):
        with pytest.raises(UpdateFailed) as caught:
            await TapoCloudCoordinator._async_update_data(coordinator)
        if hasattr(caught.value, "retry_after"):
            assert 98 <= caught.value.retry_after <= 100
        assert 98 <= caught.value.__cause__.retry_after <= 100
    assert session.post.call_count == 2


@pytest.mark.asyncio
async def test_keep_other_inventory():
    bridge, _ = _bridge(_response(429, "120"))
    bridge._async_ensure_login = AsyncMock()
    bridge.tapo.async_get_device_list = AsyncMock(
        return_value=[{"deviceId": "fixture"}]
    )
    assert await bridge.async_get_devices() == [
        {"deviceId": "fixture", "cloud_type": "tapo"}
    ]


@pytest.mark.parametrize("endpoint", ["inventory", "service"])
async def test_regional_limit_blocks_other_requests(endpoint):
    server = "https://use1-app-server.iot.i.tplinkcloud.com"
    directory = _response(200)
    directory.__aenter__.return_value.json.return_value = {
        "error_code": 0,
        "result": {"serviceUrls": {IOT_SERVICE: server}},
    }
    limited = _response(429, "120")
    bridge, session = _bridge(directory if endpoint == "inventory" else limited)
    session.get.return_value = limited
    cloud = bridge.tapo
    cloud.token = "fixture"
    with pytest.raises(TPLinkRateLimited):
        if endpoint == "inventory":
            await cloud.async_resolve_routes({"bulb"})
        else:
            await cloud.async_thing_service(server, "bulb", {})
    with pytest.raises(TPLinkRateLimited):
        await cloud.async_get_device_list()
    with pytest.raises(TPLinkRateLimited):
        await cloud.async_thing_service(server, "bulb", {})
    assert session.post.call_count == 1
    assert session.get.call_count == int(endpoint == "inventory")
    limited.__aenter__.return_value.json.assert_not_awaited()
    assert cloud.token == "fixture"


async def test_empty_peer_inventory_does_not_hide_limit():
    bridge, _ = _bridge(_response(200), _response(429, "90"))
    bridge.kasa.token = bridge.tapo.token = "fixture"
    with pytest.raises(TPLinkRateLimited) as caught:
        await bridge.async_get_devices()
    assert caught.value.retry_after == 90


async def test_setup_retries_share_limits_until_removal(monkeypatch):
    hass = MagicMock()
    hass.data = {DOMAIN: {"ssl_context": MagicMock()}}
    entry = MagicMock()
    entry.data = {"username": "user", "password": "secret", "term_id": "terminal"}
    entry.options = {"local_probe": False}
    session = Mock()
    session.post.side_effect = [_response(429, "120") for _ in range(4)]
    monkeypatch.setattr(tapo_cloud, "async_get_clientsession", lambda hass: session)
    coordinator = MagicMock()
    monkeypatch.setattr(tapo_cloud, "TapoCloudCoordinator", coordinator)

    async def refresh():
        await coordinator.call_args.args[2].async_get_devices()

    coordinator.return_value.async_config_entry_first_refresh = refresh
    for _ in range(2):
        with pytest.raises(TPLinkRateLimited):
            await tapo_cloud.async_setup_entry(hass, entry)
        assert session.post.call_count == 2
    await tapo_cloud.async_remove_entry(hass, entry)
    with pytest.raises(TPLinkRateLimited):
        await tapo_cloud.async_setup_entry(hass, entry)
    assert session.post.call_count == 4


async def test_late_429_cannot_shorten_cooldown():
    late = _response(429, "5")
    bridge, session = _bridge(late, _response(429, "180"))
    started = asyncio.Event()
    finish = asyncio.Event()

    async def wait_for_response():
        started.set()
        await finish.wait()
        return late.__aenter__.return_value

    late.__aenter__.side_effect = wait_for_response
    pending = asyncio.create_task(bridge.tapo.async_get_device_list())
    await started.wait()
    with pytest.raises(TPLinkRateLimited):
        await bridge.tapo.async_get_device_list()
    finish.set()
    with pytest.raises(TPLinkRateLimited) as caught:
        await pending
    assert 178 <= caught.value.retry_after <= 180
    assert session.post.call_count == 2


@pytest.mark.parametrize("reauth", [False, True])
async def test_form_retry_shares_cooldown_across_bridge_instances(monkeypatch, reauth):
    from custom_components.tapo_cloud import config_flow
    from custom_components.tapo_cloud.const import COOLDOWNS_KEY

    session = Mock()
    session.post.return_value = _response(429, "60")
    flow = config_flow.TapoCloudConfigFlow()
    flow.hass = MagicMock()
    flow.hass.data = {}
    flow.hass.async_add_executor_job = AsyncMock()
    if reauth:
        flow._reauth_entry = Mock(entry_id="existing")
    monkeypatch.setattr(config_flow, "async_get_clientsession", lambda hass: session)
    for _ in range(2):
        await flow._async_create_bridge("sample")
        with pytest.raises(TPLinkRateLimited):
            await flow._bridge.tapo.async_get_device_list()
    assert session.post.call_count == 1
    if reauth:
        assert (
            flow._bridge.tapo.retry_deadlines
            is flow.hass.data[COOLDOWNS_KEY]["existing"]
        )
    else:
        assert COOLDOWNS_KEY not in flow.hass.data
