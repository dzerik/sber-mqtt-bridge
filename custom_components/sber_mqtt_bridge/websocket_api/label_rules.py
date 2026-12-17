"""Admin-only preview and confirmation of opt-in label export rules."""

from __future__ import annotations

from typing import Any

import voluptuous as vol
from homeassistant.components import websocket_api
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback

from ..label_rules import plan_labels
from ._common import WS_ENTITY_IDS, requires_entry

_RULES = {
    vol.Required("labels"): [vol.All(str, vol.Length(min=1))],
    vol.Required("parents"): bool,
    vol.Required("excluded"): WS_ENTITY_IDS,
    vol.Required("keep"): WS_ENTITY_IDS,
}
"""Only user-controlled choices. The backend determines membership and ownership."""


@websocket_api.websocket_command(
    {
        vol.Required("type"): "sber_mqtt_bridge/preview_label_rules",
        vol.Optional("rules"): _RULES,
    }
)
@callback
@requires_entry
def ws_preview_label_rules(
    hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any], entry: ConfigEntry
) -> None:
    """List even unused labels and preview additions, removals and skipped channels."""
    connection.send_result(msg["id"], plan_labels(hass, entry.options, msg.get("rules")).preview)


@websocket_api.websocket_command(
    {
        vol.Required("type"): "sber_mqtt_bridge/save_label_rules",
        vol.Required("rules"): _RULES,
        vol.Required("revision"): vol.Match(r"^[0-9a-f]{64}$"),
    }
)
@callback
@requires_entry
def ws_save_label_rules(
    hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any], entry: ConfigEntry
) -> None:
    """Recheck the reviewed proposal before changing the entry in one event-loop turn."""
    plan = plan_labels(hass, entry.options, msg["rules"])
    if plan.preview["revision"] != msg["revision"] or set(msg["rules"]["labels"]) != set(
        plan.preview["rules"]["labels"]
    ):
        connection.send_error(msg["id"], "selection_changed", "Review the updated label rules")
        return
    plan.apply(hass, entry, entry.runtime_data.bridge)
    connection.send_result(msg["id"], plan.preview)
