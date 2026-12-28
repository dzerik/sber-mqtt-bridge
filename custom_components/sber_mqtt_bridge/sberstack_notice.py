"""Show one optional SberStack UI notice across standalone HACS integrations."""

from __future__ import annotations

from homeassistant.components import persistent_notification
from homeassistant.config_entries import (
    SIGNAL_CONFIG_ENTRY_CHANGED,
    ConfigEntry,
    ConfigEntryChange,
    ConfigEntryState,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.start import async_at_started
from homeassistant.helpers.translation import async_get_translations
from homeassistant.loader import async_get_custom_components

_UI = "sberstack_ui"
_PROVIDERS = ("sberhome", "sber_mqtt_bridge", "sboom_ha", "zvuk")
_NOTICE_ID = "sberstack_ui_missing"


def _notice_reason(hass: HomeAssistant, installed: bool, previous: str | None) -> str | None:
    """Check configuration, including disabled entries, without importing the panel."""
    entries = hass.config_entries.async_entries
    # Configured entries survive a reload, unlike the loaded component list.
    if not any(entries(d, include_ignore=False, include_disabled=False) for d in _PROVIDERS):
        return None
    panels = entries(_UI, include_ignore=False)
    if not panels:
        return "setup" if installed else "install"
    enabled = [panel for panel in panels if panel.disabled_by is None]
    if not enabled:
        return "enable"
    if any(panel.state is ConfigEntryState.LOADED for panel in enabled):
        return None
    if any(
        panel.state
        in (
            ConfigEntryState.SETUP_IN_PROGRESS,
            getattr(ConfigEntryState, "UNLOAD_IN_PROGRESS", None),
        )
        for panel in enabled
    ):
        # A retry is still the same failure until the panel actually loads.
        return "check" if previous == "check" else None
    return "check"


@callback
def async_watch_sberstack_ui(hass: HomeAssistant, domain: str) -> None:
    """Register one HA-lifetime listener even when several providers start together.

    Args:
        hass: Home Assistant instance.
        domain: Provider supplying the shared translation strings.
    """
    if _NOTICE_ID in hass.data:
        return

    async def _started(hass: HomeAssistant) -> None:
        installed = _UI in await async_get_custom_components(hass)
        translations = await async_get_translations(hass, hass.config.language, "common", {domain})
        prefix = f"component.{domain}.common.sberstack_ui_"
        previous: str | None = None

        @callback
        def _refresh() -> None:
            nonlocal previous
            reason = _notice_reason(hass, installed, previous)
            # Do not recreate a manually dismissed notice on unrelated entry updates.
            if reason == previous:
                return
            previous = reason
            if reason is None:
                persistent_notification.async_dismiss(hass, _NOTICE_ID)
                return
            guidance = translations[prefix + reason].format(
                install_url="https://github.com/dzerik/ha-sberstack-ui#readme"
            )
            persistent_notification.async_create(
                hass,
                f"{translations[prefix + 'limits']}\n\n{guidance}",
                title=translations[prefix + "title"],
                notification_id=_NOTICE_ID,
            )

        @callback
        def _changed(change: ConfigEntryChange, entry: ConfigEntry) -> None:
            if entry.domain == _UI or entry.domain in _PROVIDERS:
                _refresh()

        async_dispatcher_connect(hass, SIGNAL_CONFIG_ENTRY_CHANGED, _changed)
        _refresh()

    hass.data[_NOTICE_ID] = async_at_started(hass, _started)
