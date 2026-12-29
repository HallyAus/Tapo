"""HTTP throttling checks with a fake transport and monotonic clock."""

import asyncio
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
from unittest.mock import AsyncMock, MagicMock, Mock

import pytest
from homeassistant.helpers.update_coordinator import UpdateFailed

from custom_components.tapo_cloud.api import TPLinkCloudBridge, TPLinkCloudError
from custom_components.tapo_cloud.coordinator import TapoCloudCoordinator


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
    with pytest.raises(TPLinkCloudError) as caught:
        await bridge.kasa.async_get_device_list()
    assert caught.value.retry_after == seconds
    clock.return_value += seconds - 0.5
    with pytest.raises(TPLinkCloudError) as caught:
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
    with pytest.raises(TPLinkCloudError) as caught:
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
        assert 98 <= caught.value.retry_after <= 100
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
