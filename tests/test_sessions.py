"""Offline checks for session sharing across cloud and device requests."""

import asyncio
from unittest.mock import AsyncMock

import pytest

from custom_components.tapo_cloud.api import (
    TPLinkAuthError,
    TPLinkCloudBridge,
    TPLinkCloudError,
    TPLinkMFARequiredError,
    TPLinkTokenExpiredError,
)

DEVICE = {
    "deviceId": "bulb",
    "appServerUrlV2": "https://euw1-app-server.iot.i.tplinknbu.com",
    "status": 0,
}
READ = {"method": "get_device_info"}


@pytest.fixture
def bridge():
    client = TPLinkCloudBridge(None, None, "user", "password", "terminal")
    client.kasa.token = "kasa"
    client.kasa.async_get_device_list = AsyncMock(
        return_value=[dict(DEVICE, deviceId=str(i)) for i in range(3)]
    )
    client.kasa.async_passthrough = AsyncMock(return_value={"ok": True})
    client.tapo.token = "old"
    client.tapo.async_get_device_list = AsyncMock(return_value=[])
    client.tapo.async_thing_service = AsyncMock(return_value={"device_on": False})
    return client


@pytest.mark.parametrize(
    "failure", [TPLinkAuthError, TPLinkMFARequiredError, TPLinkCloudError]
)
async def test_optional_login_failure_lasts_one_poll(bridge, failure):
    tapo = bridge.tapo
    tapo.token = None

    async def login(*args):
        if tapo.async_login.await_count == 1:
            raise failure("login failed")
        tapo.token = "new"

    tapo.async_login = AsyncMock(side_effect=login)
    devices = await bridge.async_get_devices()
    assert len(devices) == 3
    for device in devices:
        with pytest.raises(failure, match="login failed"):
            await bridge.async_smart_request(device, READ)
    tapo.async_login.assert_awaited_once()
    tapo.async_thing_service.assert_not_awaited()

    for device in await bridge.async_get_devices():
        assert await bridge.async_smart_request(device, READ) == {"device_on": False}
    assert tapo.async_login.await_count == 2
    assert tapo.async_thing_service.await_count == 3


async def test_list_error_with_valid_session_allows_smart_requests(bridge):
    bridge.tapo.async_get_device_list.side_effect = TPLinkCloudError(
        "list failed", -20104
    )
    devices = await bridge.async_get_devices()
    assert await bridge.async_smart_request(devices[0], READ) == {"device_on": False}


@pytest.mark.parametrize("fail", [False, True])
async def test_concurrent_expiry_shares_renewal_without_blocking_kasa(bridge, fail):
    tapo = bridge.tapo
    tapo.refresh_token = "refresh"
    all_started = asyncio.Barrier(3)
    renewing = asyncio.Event()
    resume = asyncio.Event()
    renewed = asyncio.Event()

    async def service(server, device_id, command):
        if tapo.token == "old":
            await all_started.wait()
            if device_id == "0":
                await renewed.wait()  # Delayed rejection of the original token.
            raise TPLinkTokenExpiredError("expired")
        assert tapo.token == "new"
        return {"device_on": False}

    async def renew():
        renewing.set()
        await resume.wait()
        renewed.set()
        if fail:
            raise TPLinkAuthError("renewal failed")
        tapo.token = "new"

    tapo.async_thing_service.side_effect = service
    tapo.async_refresh_login = AsyncMock(side_effect=renew)
    devices = await bridge.async_get_devices()
    reads = asyncio.gather(
        *(bridge.async_smart_request(device, READ) for device in devices),
        return_exceptions=True,
    )
    try:
        await asyncio.wait_for(renewing.wait(), 1)
        kasa = bridge.async_device_request(
            {"deviceId": "plug"}, {"system": {"get_sysinfo": None}}
        )
        assert await asyncio.wait_for(kasa, 1) == {"ok": True}
    finally:
        resume.set()
        results = await asyncio.wait_for(reads, 1)

    tapo.async_refresh_login.assert_awaited_once()
    if fail:
        assert all(isinstance(result, TPLinkAuthError) for result in results)
    else:
        assert results == [{"device_on": False}] * 3


async def test_rejected_replacement_token_stops_retries_for_poll(bridge):
    async def renew():
        bridge.tapo.token = "new"

    bridge.tapo.refresh_token = "refresh"
    bridge.tapo.async_refresh_login = AsyncMock(side_effect=renew)
    bridge.tapo.async_thing_service.side_effect = TPLinkTokenExpiredError("expired")
    for device in await bridge.async_get_devices():
        with pytest.raises(TPLinkTokenExpiredError):
            await bridge.async_smart_request(device, READ)
    bridge.tapo.async_refresh_login.assert_awaited_once()
    assert bridge.tapo.async_thing_service.await_count == 2


async def test_smart_write_is_never_replayed_on_expiry(bridge):
    bridge.tapo.async_thing_service.side_effect = TPLinkTokenExpiredError("expired")
    write = {"method": "set_device_info", "params": {"device_on": True}}
    with pytest.raises(TPLinkTokenExpiredError):
        await bridge.async_smart_request(DEVICE, write)
    bridge.tapo.async_thing_service.assert_awaited_once()
    assert bridge.tapo.token is None


@pytest.mark.parametrize("failure", [TPLinkAuthError, TPLinkMFARequiredError])
async def test_repeated_optional_rejections_pause_only_the_affected_cloud(bridge, failure):
    tapo = bridge.tapo
    tapo.token = None
    tapo.async_login = AsyncMock(side_effect=failure("rejected"))
    for _ in range(5):
        assert len(await bridge.async_get_devices()) == 3
    assert bridge.kasa.async_get_device_list.await_count == 5
    assert tapo.async_login.await_count == 2
    assert bridge._retry_login_at[tapo] > asyncio.get_running_loop().time()

    bridge._retry_login_at[tapo] = 0

    async def recovered(*_):
        tapo.token = "new"

    tapo.async_login.side_effect = recovered
    await bridge.async_get_devices()
    assert tapo.async_login.await_count == 3
    assert tapo not in bridge._retry_login_at and tapo not in bridge._rejections


async def test_locked_account_is_not_retried_next_poll(bridge):
    from custom_components.tapo_cloud.api import ERR_ACCOUNT_LOCKED

    bridge.tapo.token = None
    bridge.tapo.async_login = AsyncMock(
        side_effect=TPLinkAuthError("locked", ERR_ACCOUNT_LOCKED)
    )
    for _ in range(3):
        await bridge.async_get_devices()
    bridge.tapo.async_login.assert_awaited_once()
