"""Check the SberStack notice using HA's config entries and dispatcher."""

from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.config_entries import (
    ConfigEntryDisabler,
    ConfigEntryState,
)
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.sber_mqtt_bridge import sberstack_notice as notice

pytestmark = pytest.mark.usefixtures("enable_custom_integrations")

DOMAIN = "sber_mqtt_bridge"
UI = "sberstack_ui"


@pytest.mark.parametrize("installed", [False, True])
async def test_notice_lifecycle(hass, installed):
    """Defer until startup, share one warning and respect dismissal during reload."""
    provider = MockConfigEntry(domain=DOMAIN)
    provider.add_to_hass(hass)
    hass.config.language = "ru"
    with (
        patch.object(notice, "async_at_started") as started,
        patch.object(
            notice, "async_get_custom_components", AsyncMock(return_value={UI: object()} if installed else {})
        ),
        patch.object(notice.persistent_notification, "async_create") as create,
        patch.object(notice.persistent_notification, "async_dismiss") as dismiss,
    ):
        notice.async_watch_sberstack_ui(hass, DOMAIN)
        notice.async_watch_sberstack_ui(hass, "sboom_ha")
        started.assert_called_once()
        create.assert_not_called()
        await started.call_args.args[1](hass)
        await hass.async_block_till_done()
        create.assert_called_once()
        message = create.call_args.args[1]
        assert "ограничен" in message
        assert ("github.com/dzerik/ha-sberstack-ui" in message) is not installed
        assert "/config/integrations" in message
        assert create.call_args.kwargs["notification_id"] == "sberstack_ui_missing"

        provider.mock_state(hass, ConfigEntryState.NOT_LOADED)
        provider.mock_state(hass, ConfigEntryState.LOADED)
        await hass.async_block_till_done()
        create.assert_called_once()
        panel = MockConfigEntry(domain=UI, state=ConfigEntryState.SETUP_IN_PROGRESS)
        panel.add_to_hass(hass)
        panel.mock_state(hass, ConfigEntryState.LOADED)
        await hass.async_block_till_done()
        dismiss.assert_called_once_with(hass, "sberstack_ui_missing")
        create.assert_called_once()


async def test_panel_states_and_no_provider(hass):
    """Only configured providers need the notice, and a disabled panel needs no download."""
    with (
        patch.object(notice, "async_at_started") as started,
        patch.object(notice, "async_get_custom_components", AsyncMock(return_value={})),
        patch.object(notice.persistent_notification, "async_create") as create,
        patch.object(notice.persistent_notification, "async_dismiss") as dismiss,
    ):
        notice.async_watch_sberstack_ui(hass, DOMAIN)
        await started.call_args.args[1](hass)
        provider = MockConfigEntry(domain=DOMAIN, disabled_by=ConfigEntryDisabler.USER)
        provider.add_to_hass(hass)
        panel = MockConfigEntry(domain=UI, state=ConfigEntryState.LOADED)
        panel.add_to_hass(hass)
        active = MockConfigEntry(domain=DOMAIN)
        active.add_to_hass(hass)
        panel.mock_state(hass, ConfigEntryState.SETUP_IN_PROGRESS)
        await hass.async_block_till_done()
        create.assert_not_called()

        panel.mock_state(hass, ConfigEntryState.SETUP_ERROR)
        await hass.async_block_till_done()
        assert "github.com" not in create.call_args.args[1]
        assert "SberStack UI" in create.call_args.args[1]
        panel.mock_state(hass, ConfigEntryState.SETUP_IN_PROGRESS)
        await hass.async_block_till_done()
        panel.mock_state(hass, ConfigEntryState.SETUP_RETRY)
        await hass.async_block_till_done()
        create.assert_called_once()
        dismiss.assert_not_called()
        object.__setattr__(panel, "disabled_by", ConfigEntryDisabler.USER)
        panel.mock_state(hass, ConfigEntryState.NOT_LOADED)
        await hass.async_block_till_done()
        assert "github.com" not in create.call_args.args[1]
        assert create.call_count == 2

        object.__setattr__(active, "disabled_by", ConfigEntryDisabler.USER)
        active.mock_state(hass, ConfigEntryState.NOT_LOADED)
        await hass.async_block_till_done()
        dismiss.assert_called_once_with(hass, "sberstack_ui_missing")
