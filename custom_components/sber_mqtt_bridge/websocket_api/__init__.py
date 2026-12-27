"""WebSocket API package for Sber MQTT Bridge panel.

Provides real-time device and connection data to the frontend SPA panel
via Home Assistant native WebSocket commands.  Split across domain
modules to keep per-file size and concerns focused:

- ``_common``         — shared ``get_bridge`` / ``get_config_entry`` helpers
- ``status``          — connection status, devices listing, device detail,
                        publish-one-status, related sensors, republish
- ``entities``        — add / remove / clear / override
- ``links``           — set_entity_links / auto_link_all
- ``devices_grouped`` — device-centric wizard: list_categories /
                        list_devices_for_category / add_ha_device
- ``raw``             — raw config / state inspection + direct MQTT send
- ``io_export``       — export / import / update_redefinitions
- ``settings``        — get_settings / update_settings
- ``log``             — message_log / clear_message_log / subscribe_messages
- ``traces``          — correlation-timeline traces (DevTools #1)
- ``diffs``           — state-payload diffs (DevTools #2)
- ``replay``          — replay / inject Sber messages (DevTools #3)
- ``validation``      — Sber schema validation issues (DevTools #4)
- ``reference``       — documented Sber vocabulary (feature names)
- ``diagnose``        — per-entity diagnostic advisor (DevTools #5)

All public ``ws_*`` command functions are re-exported at package level
for test introspection.
"""

from __future__ import annotations

import logging

from homeassistant.components import websocket_api
from homeassistant.core import HomeAssistant, callback

from ..const import DOMAIN
from .confirmations import (
    ws_clear_command_confirmations,
    ws_command_confirmations,
    ws_subscribe_command_confirmations,
)
from .devices_grouped import (
    ws_add_ha_device,
    ws_list_categories,
    ws_list_devices_for_category,
    ws_suggest_links,
)
from .diagnose import ws_diagnose_entity
from .diffs import ws_clear_state_diffs, ws_list_state_diffs, ws_subscribe_state_diffs
from .entities import (
    ws_add_entities,
    ws_clear_all,
    ws_remove_entities,
    ws_set_publication,
    ws_set_type_override,
    ws_update_entity_options,
    ws_update_gate_options,
)
from .io_export import ws_export, ws_import, ws_update_redefinitions
from .label_rules import ws_preview_label_rules, ws_save_label_rules
from .links import ws_auto_link_all, ws_set_entity_links
from .log import ws_clear_message_log, ws_message_log, ws_subscribe_messages
from .raw import ws_raw_config, ws_raw_states, ws_send_raw_config, ws_send_raw_state
from .reference import ws_feature_labels
from .replay import ws_command_schema, ws_inject_sber_message, ws_replay_message
from .selection import ws_add_selection, ws_list_selection
from .settings import (
    ws_download_certificate,
    ws_get_settings,
    ws_inspect_certificate,
    ws_remove_trusted_certificate,
    ws_trust_certificate,
    ws_update_settings,
)
from .status import (
    ws_capabilities,
    ws_device_detail,
    ws_get_devices,
    ws_get_status,
    ws_publish_one_status,
    ws_related_sensors,
    ws_republish,
)
from .traces import ws_clear_traces, ws_get_trace, ws_list_traces, ws_subscribe_traces
from .validation import (
    ws_clear_validation_issues,
    ws_list_validation_issues,
    ws_subscribe_validation_issues,
)

_LOGGER = logging.getLogger(__name__)

__all__ = [
    "async_setup_websocket_api",
    # Re-exports for tests / external use
    "ws_add_entities",
    "ws_add_ha_device",
    "ws_add_selection",
    "ws_auto_link_all",
    "ws_capabilities",
    "ws_clear_all",
    "ws_clear_message_log",
    "ws_clear_state_diffs",
    "ws_clear_traces",
    "ws_clear_validation_issues",
    "ws_command_schema",
    "ws_device_detail",
    "ws_diagnose_entity",
    "ws_download_certificate",
    "ws_export",
    "ws_feature_labels",
    "ws_get_devices",
    "ws_get_settings",
    "ws_get_status",
    "ws_get_trace",
    "ws_import",
    "ws_inject_sber_message",
    "ws_inspect_certificate",
    "ws_list_categories",
    "ws_list_devices_for_category",
    "ws_list_selection",
    "ws_list_state_diffs",
    "ws_list_traces",
    "ws_list_validation_issues",
    "ws_message_log",
    "ws_preview_label_rules",
    "ws_publish_one_status",
    "ws_raw_config",
    "ws_raw_states",
    "ws_related_sensors",
    "ws_remove_entities",
    "ws_remove_trusted_certificate",
    "ws_replay_message",
    "ws_republish",
    "ws_save_label_rules",
    "ws_send_raw_config",
    "ws_send_raw_state",
    "ws_set_entity_links",
    "ws_set_publication",
    "ws_set_type_override",
    "ws_subscribe_messages",
    "ws_subscribe_state_diffs",
    "ws_subscribe_traces",
    "ws_subscribe_validation_issues",
    "ws_suggest_links",
    "ws_trust_certificate",
    "ws_update_entity_options",
    "ws_update_gate_options",
    "ws_update_redefinitions",
    "ws_update_settings",
]


_COMMANDS = (
    # Status / device listing
    ws_get_devices,
    ws_capabilities,
    ws_get_status,
    ws_republish,
    ws_related_sensors,
    ws_publish_one_status,
    ws_device_detail,
    # Device-centric wizard (v1.26.0)
    ws_list_categories,
    ws_list_devices_for_category,
    ws_add_ha_device,
    ws_list_selection,
    ws_add_selection,
    ws_preview_label_rules,
    ws_save_label_rules,
    # Entity management (raw / fallback)
    ws_add_entities,
    ws_remove_entities,
    ws_set_publication,
    ws_set_type_override,
    ws_update_entity_options,
    ws_update_gate_options,
    ws_clear_all,
    # Linking
    ws_set_entity_links,
    ws_auto_link_all,
    ws_suggest_links,
    # Import / export / redefinitions
    ws_export,
    ws_import,
    ws_update_redefinitions,
    # DevTools raw + message log
    ws_raw_config,
    ws_raw_states,
    ws_send_raw_config,
    ws_send_raw_state,
    ws_message_log,
    ws_clear_message_log,
    ws_subscribe_messages,
    # DevTools correlation timeline (v1.32.0)
    ws_list_traces,
    ws_get_trace,
    ws_clear_traces,
    ws_subscribe_traces,
    ws_command_confirmations,
    ws_clear_command_confirmations,
    ws_subscribe_command_confirmations,
    # DevTools state diffs (v1.33.0)
    ws_list_state_diffs,
    ws_clear_state_diffs,
    ws_subscribe_state_diffs,
    # DevTools replay / inject (v1.34.0)
    ws_inject_sber_message,
    ws_replay_message,
    ws_command_schema,
    # DevTools schema validation (v1.35.0)
    ws_list_validation_issues,
    ws_clear_validation_issues,
    ws_subscribe_validation_issues,
    # DevTools entity diagnose (v1.36.0)
    ws_diagnose_entity,
    # Documented Sber vocabulary for the panel (fetched once per page)
    ws_feature_labels,
    # Settings
    ws_get_settings,
    ws_update_settings,
    ws_inspect_certificate,
    ws_download_certificate,
    ws_trust_certificate,
    ws_remove_trusted_certificate,
)
"""All command handlers, in registration order."""


@callback
def async_setup_websocket_api(hass: HomeAssistant) -> None:
    """Register WebSocket API commands for the Sber MQTT Bridge panel.

    Idempotent — skips registration if already done for this HA instance.

    Every command is registered behind :func:`websocket_api.require_admin`
    at this single choke point (instead of per-handler decorators) so a
    future command added to :data:`_COMMANDS` is admin-only by
    construction.  The integration is administrative by nature: its
    commands mutate the config entry, publish arbitrary payloads to the
    Sber cloud broker, inject commands that bypass per-user entity
    permissions, and expose the full MQTT traffic log — none of that may
    be reachable by non-admin HA users.

    Args:
        hass: Home Assistant core instance.
    """
    marker = f"{DOMAIN}_ws_registered"
    if hass.data.get(marker):
        return
    hass.data[marker] = True
    for command in _COMMANDS:
        websocket_api.async_register_command(hass, websocket_api.require_admin(command))
    _LOGGER.debug("Sber MQTT Bridge WebSocket API registered (admin-only)")
