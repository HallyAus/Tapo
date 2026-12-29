"""Reauthentication must preserve the identity of an existing entry."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from custom_components.tapo_cloud.config_flow import TapoCloudConfigFlow


def _flow(unique_id):
    flow = TapoCloudConfigFlow()
    flow._get_reauth_entry = Mock(
        return_value=SimpleNamespace(unique_id=unique_id, data={"username": "first"})
    )
    flow.async_show_form = Mock(side_effect=lambda **kwargs: kwargs)
    flow._async_create_bridge = AsyncMock()
    flow._bridge = Mock()
    flow._bridge.cloud_for.return_value.async_login = AsyncMock()
    flow.async_update_reload_and_abort = Mock()
    return flow


@pytest.mark.asyncio
@pytest.mark.parametrize("unique_id", ["first", None])
async def test_different_account_is_rejected_before_login(unique_id):
    flow = _flow(unique_id)
    await flow.async_step_reauth({"username": "first"})
    result = await flow.async_step_user({"username": "other", "password": ""})
    flow._async_create_bridge.assert_not_awaited()
    flow.async_update_reload_and_abort.assert_not_called()
    assert result["errors"] == {"base": "wrong_account"}


@pytest.mark.asyncio
@pytest.mark.parametrize("unique_id", ["first", None])
async def test_original_identity_can_retry_after_typo(unique_id):
    flow = _flow(unique_id)
    await flow.async_step_reauth({"username": "first"})
    await flow.async_step_user({"username": "other", "password": ""})
    await flow.async_step_user({"username": " FIRST ", "password": ""})
    flow._async_create_bridge.assert_awaited_once()
    flow.async_update_reload_and_abort.assert_called_once()
    assert (
        flow.async_update_reload_and_abort.call_args.kwargs["data"]["username"]
        == "FIRST"
    )
