"""Entity linking commands.

Covers post-add link management (``ws_set_entity_links``,
``ws_auto_link_all``) for entities that are already exposed.  The
initial linking during device add is handled by the device-centric
wizard commands in :mod:`.devices_grouped`.
"""

from __future__ import annotations

import logging
from typing import Any

import voluptuous as vol
from homeassistant.components import websocket_api
from homeassistant.core import HomeAssistant
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import entity_registry as er

from ..const import CONF_ENTITY_LINKS, CONF_EXPOSED_ENTITIES
from ..linking import LinkIndex
from ._common import (  # noqa: F401 — get_config_entry re-exported for test patching
    WS_ENTITY_ID,
    apply_entity_changes,
    get_bridge,
    get_config_entry,
    requires_entry,
)
from .export_issues import ISSUE_SCHEMA, export_issues

_LOGGER = logging.getLogger(__name__)


@websocket_api.websocket_command(
    {
        vol.Required("type"): "sber_mqtt_bridge/set_entity_links",
        vol.Optional("expected_issue"): ISSUE_SCHEMA,
        vol.Required("entity_id"): WS_ENTITY_ID,
        # role -> linked entity_id; values are validated as entity ids so
        # arbitrary strings / nested structures cannot poison entry.options.
        vol.Required("links"): vol.Schema({cv.string: WS_ENTITY_ID}),
    }
)
@websocket_api.async_response
@requires_entry
async def ws_set_entity_links(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: dict[str, Any],
    entry: Any,
) -> None:
    """Set linked entities for a primary entity."""
    entity_id: str = msg["entity_id"]
    new_links: dict[str, str] = msg["links"]

    exposed = set(entry.options.get(CONF_EXPOSED_ENTITIES, []))
    if entity_id not in exposed:
        connection.send_error(msg["id"], "not_exposed", f"{entity_id} is not in exposed entities")
        return

    existing_links = dict(entry.options.get(CONF_ENTITY_LINKS, {}))
    if (expected := msg.get("expected_issue")) is not None:
        remaining = dict(existing_links.get(entity_id, {}))
        if (
            expected["kind"] != "missing_link"
            or expected["entity_id"] != entity_id
            or expected not in export_issues(hass, entry.options)
            or remaining.pop(expected["role"], None) != expected["linked_id"]
            or remaining != new_links
        ):
            connection.send_error(msg["id"], "stale_export", "The linked entities have changed")
            return
    for linked_id in new_links.values():
        if linked_id in existing_links:
            connection.send_error(
                msg["id"],
                "circular_link",
                f"{linked_id} is already a primary entity with links — cannot link it",
            )
            return
        if linked_id == entity_id:
            connection.send_error(msg["id"], "self_link", "Cannot link entity to itself")
            return

    all_links = dict(entry.options.get(CONF_ENTITY_LINKS, {}))
    if new_links:
        all_links[entity_id] = new_links
    else:
        all_links.pop(entity_id, None)

    new_options = dict(entry.options)
    new_options[CONF_ENTITY_LINKS] = all_links
    hass.config_entries.async_update_entry(entry, options=new_options)
    apply_entity_changes(get_bridge(hass), f"links of {entity_id} changed in the panel")

    connection.send_result(msg["id"], {"success": True, "links": new_links})


@websocket_api.websocket_command(
    {
        vol.Required("type"): "sber_mqtt_bridge/auto_link_all",
    }
)
@websocket_api.async_response
@requires_entry
async def ws_auto_link_all(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: dict[str, Any],
    entry: Any,
) -> None:
    """Auto-link all exposed entities by shared device_id."""
    # ``requires_entry`` only passes a loaded entry, and a loaded entry
    # always carries the bridge (set before setup returns).
    bridge = entry.runtime_data.bridge

    entity_reg = er.async_get(hass)
    all_links: dict[str, dict[str, str]] = dict(entry.options.get(CONF_ENTITY_LINKS, {}))
    linked_count = 0

    # Resolve against one snapshot. A saved manual choice wins, even when
    # its original owner is not currently loaded.
    reserved = {sensor for bindings in all_links.values() for sensor in bindings.values()}
    exposed = set(entry.options.get(CONF_EXPOSED_ENTITIES, ()))
    index = LinkIndex()
    for item in entity_reg.entities.values():
        if not item.disabled:
            index.add(item, available=item.entity_id not in exposed and item.entity_id not in reserved)

    for primary_id, primary_entity in sorted(bridge.entities.items()):
        primary_reg = entity_reg.async_get(primary_id)
        if not primary_reg or not primary_reg.device_id:
            continue
        if primary_id in all_links:
            continue

        linkable_roles = primary_entity.LINKABLE_ROLES
        if not linkable_roles:
            continue

        suggestions = index.select(primary_id, primary_reg.device_id, linkable_roles)
        new_links = {role: sensor for role, sensor in suggestions.items() if sensor not in reserved}
        if new_links:
            reserved.update(new_links.values())
            all_links[primary_id] = new_links
            linked_count += len(new_links)

    if linked_count > 0:
        new_options = dict(entry.options)
        new_options[CONF_ENTITY_LINKS] = all_links
        hass.config_entries.async_update_entry(entry, options=new_options)
        apply_entity_changes(bridge, "sensors auto-linked in the panel")

    connection.send_result(
        msg["id"],
        {
            "linked_count": linked_count,
            "devices_affected": sum(1 for v in all_links.values() if v),
        },
    )
