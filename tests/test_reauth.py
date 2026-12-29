"""Reauthentication must stay bound to the original TP-Link account."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from homeassistant.data_entry_flow import FlowResultType

from custom_components.tapo_cloud.api import TPLinkCloudBridge, TPLinkMFARequiredError
from custom_components.tapo_cloud.config_flow import TapoCloudConfigFlow


@pytest.fixture
def flow():
    entry = SimpleNamespace(
        unique_id="owner@example.com",
        data={"username": "Owner@example.com", "term_id": "terminal"},
    )
    flow = TapoCloudConfigFlow()
    flow.context = {"source": "reauth"}
    flow.hass = Mock()
    flow.hass.data = {}
    flow.hass.config_entries.flow.async_progress_by_handler.return_value = []
    flow._get_reauth_entry = Mock(return_value=entry)
    flow._async_create_bridge = AsyncMock()
    flow.async_update_reload_and_abort = Mock()
    return flow


@pytest.mark.parametrize(
    "unique_id,stored_username",
    [
        ("owner@example.com", "Owner@example.com"),
        ("owner@example.com", "other@example.com"),  # Old, mismatched entry data.
        (None, "Owner@example.com"),
    ],
)
async def test_other_account_stops_before_login(flow, unique_id, stored_username):
    entry = flow._get_reauth_entry.return_value
    entry.unique_id = unique_id
    entry.data["username"] = stored_username
    await flow.async_step_reauth(entry.data)
    result = await flow.async_step_user(
        {"username": "other@example.com", "password": "unused"}
    )
    assert result["type"] == FlowResultType.ABORT
    assert result["reason"] == "unique_id_mismatch"
    flow._async_create_bridge.assert_not_awaited()
    flow.async_update_reload_and_abort.assert_not_called()


@pytest.mark.parametrize("unique_id", ["owner@example.com", None])
async def test_same_account_can_complete_mfa(flow, unique_id):
    entry = flow._get_reauth_entry.return_value
    entry.unique_id = unique_id
    await flow.async_step_reauth(entry.data)
    bridge = TPLinkCloudBridge(None, None, "", "", "terminal")
    flow._bridge = bridge
    bridge.kasa.async_login = AsyncMock()
    bridge.tapo.async_login = AsyncMock(side_effect=TPLinkMFARequiredError("MFA"))
    bridge.tapo.async_verify_mfa = AsyncMock()

    result = await flow.async_step_user(
        {"username": "  OWNER@Example.com  ", "password": "new password"}
    )
    assert result["step_id"] == "mfa"
    flow.async_update_reload_and_abort.assert_not_called()
    await flow.async_step_mfa({"code": "123456"})
    bridge.tapo.async_verify_mfa.assert_awaited_once_with(
        "OWNER@Example.com", "new password", "123456"
    )
    flow.async_update_reload_and_abort.assert_called_once()
    update = flow.async_update_reload_and_abort.call_args
    assert update.args[0] is entry
    assert update.kwargs["data"]["term_id"] == "terminal"
    assert update.kwargs["data"]["username"] == "OWNER@Example.com"
