"""Reauthentication must stay bound to the original TP-Link account."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from homeassistant.data_entry_flow import FlowResultType

from custom_components.tapo_cloud.api import (
    TPLinkAuthError,
    TPLinkCloudBridge,
    TPLinkMFARequiredError,
)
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
    flow._bridge = Mock()
    login = flow._bridge.cloud_for.return_value.async_login = AsyncMock()
    result = await flow.async_step_user(
        {"username": "other@example.com", "password": "unused"}
    )
    flow._async_create_bridge.assert_not_awaited()
    login.assert_not_awaited()
    flow.async_update_reload_and_abort.assert_not_called()
    assert result["type"] == FlowResultType.FORM
    assert result["step_id"] == "user"
    assert result["errors"] == {"base": "wrong_account"}
    assert flow._password is None
    assert flow._username == (unique_id or stored_username)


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

    retry = await flow.async_step_user(
        {"username": "other@example.com", "password": "wrong password"}
    )
    assert retry["errors"] == {"base": "wrong_account"}
    flow._async_create_bridge.assert_not_awaited()
    bridge.kasa.async_login.assert_not_awaited()
    bridge.tapo.async_login.assert_not_awaited()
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
    assert update.kwargs["data"]["password"] == "new password"


async def test_failed_password_is_discarded_before_retry(flow):
    entry = flow._get_reauth_entry.return_value
    await flow.async_step_reauth(entry.data)
    bridge = TPLinkCloudBridge(None, None, "", "", "terminal")
    flow._bridge = bridge
    for cloud in (bridge.kasa, bridge.tapo):
        cloud.async_login = AsyncMock(side_effect=TPLinkAuthError("rejected"))
    form = await flow.async_step_user(
        {"username": "owner@example.com", "password": "first attempt"}
    )
    assert form["errors"] == {"base": "invalid_auth"}
    assert flow._bridge is None and flow._password is None
    retry = await flow.async_step_user(
        {"username": "another@example.com", "password": "second attempt"}
    )
    assert retry["errors"] == {"base": "wrong_account"}
    assert flow._bridge is None and flow._password is None
    flow._async_create_bridge.assert_awaited_once()
    flow.async_update_reload_and_abort.assert_not_called()


@pytest.mark.parametrize("before_submission", [True, False])
async def test_identity_change_during_mfa_does_not_overwrite_account(
    flow, before_submission
):
    entry = flow._get_reauth_entry.return_value
    await flow.async_step_reauth(entry.data)
    bridge = TPLinkCloudBridge(None, None, "", "", "terminal")
    flow._bridge = bridge
    bridge.kasa.async_login = AsyncMock()
    bridge.tapo.async_login = AsyncMock(side_effect=TPLinkMFARequiredError("MFA"))

    def change_identity(*_args):
        entry.unique_id = "changed@example.com"

    bridge.tapo.async_verify_mfa = AsyncMock(side_effect=change_identity)
    await flow.async_step_user({"username": "owner@example.com", "password": "test"})
    if before_submission:
        change_identity()
    result = await flow.async_step_mfa({"code": "123456"})
    assert bridge.tapo.async_verify_mfa.await_count == (0 if before_submission else 1)
    assert result["reason"] == "unique_id_mismatch"
    flow.async_update_reload_and_abort.assert_not_called()


@pytest.mark.parametrize("stored", ["", "  ", None])
async def test_missing_identity_aborts(flow, stored):
    entry = flow._get_reauth_entry.return_value
    entry.unique_id = None
    entry.data["username"] = stored
    result = await flow.async_step_reauth(entry.data)
    assert result["reason"] == "unique_id_mismatch"
    flow._async_create_bridge.assert_not_awaited()
    flow.async_update_reload_and_abort.assert_not_called()


async def test_missing_bridge_aborts(flow):
    await flow.async_step_reauth(flow._get_reauth_entry.return_value.data)
    flow._password = "attempt"
    flow._cloud_states = {"kasa": "ok", "tapo": "ok"}
    assert (await flow._async_advance())["reason"] == "invalid_flow_state"
    assert flow._finish()["reason"] == "invalid_flow_state"
    assert (await flow.async_step_mfa())["reason"] == "invalid_flow_state"
    flow.async_update_reload_and_abort.assert_not_called()


@pytest.mark.parametrize("challenge", [None, "unknown", "kasa"])
async def test_mfa_requires_a_matching_challenge(flow, challenge):
    await flow.async_step_reauth(flow._get_reauth_entry.return_value.data)
    flow._password = "attempt"
    flow._bridge = Mock()
    flow._cloud_states = {"kasa": "ok", "tapo": "mfa"}
    flow._mfa_cloud = challenge
    result = await flow.async_step_mfa({"code": "123456"})
    assert result["reason"] == "invalid_flow_state"
    assert (await flow._async_advance())["reason"] == "invalid_flow_state"
    assert flow._finish()["reason"] == "invalid_flow_state"
    flow._bridge.cloud_for.assert_not_called()
    flow.async_update_reload_and_abort.assert_not_called()


async def test_mfa_cannot_resume_without_credentials(flow):
    await flow.async_step_reauth(flow._get_reauth_entry.return_value.data)
    flow._bridge = Mock()
    flow._cloud_states = {"kasa": "ok", "tapo": "mfa"}
    flow._mfa_cloud = "tapo"
    result = await flow.async_step_mfa({"code": "123456"})
    assert result["reason"] == "invalid_flow_state"
    flow._bridge.cloud_for.assert_not_called()
    flow.async_update_reload_and_abort.assert_not_called()
