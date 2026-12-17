"""Administrative WebSocket commands for selecting channels across HA devices."""

from __future__ import annotations

import hashlib
import json
from typing import Any

import voluptuous as vol
from homeassistant.components import websocket_api
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import label_registry as lr

from ..const import CONF_ENTITY_TYPE_OVERRIDES, CONF_EXPOSED_ENTITIES
from ..entity_selection import SelectionCatalog
from ..sber_entity_map import SUPPORTED_DOMAINS, build_probe_entity
from ._common import WS_ENTITY_ID, requires_entry
from .entities import add_entities


def _selection(hass: HomeAssistant, entry: ConfigEntry, requested: set[str] | None = None) -> dict[str, Any]:
    """Describe new supported channels, without exposing full HA registry entries.

    Args:
        hass: Home Assistant instance.
        entry: Current bridge settings.
        requested: Only build these rows when checking a submission.

    Returns:
        New channels, used label names and the size of the saved export.
    """
    exposed = set(entry.options.get(CONF_EXPOSED_ENTITIES, []))
    overrides = entry.options.get(CONF_ENTITY_TYPE_OVERRIDES, {})
    catalog = SelectionCatalog(hass, exposed)
    recommended = catalog.bulk(SUPPORTED_DOMAINS).additions
    devices = dr.async_get(hass)
    areas = ar.async_get(hass)
    labels = lr.async_get(hass)
    names: dict[str, str] = {}
    channels = []
    for item in catalog.entries:
        eid = item.entity_id
        if eid in exposed or item.domain not in SUPPORTED_DOMAINS or (requested is not None and eid not in requested):
            continue
        probe = build_probe_entity(item, overrides.get(eid), hass=hass)
        if probe is None:
            continue
        device = devices.async_get(item.device_id) if item.device_id else None
        area_id = item.area_id or (device.area_id if device else None)
        area = areas.async_get_area(area_id) if area_id else None
        state = hass.states.get(eid)
        manual_reason = catalog.manual_reason(item)
        row: dict[str, Any] = {
            "entity_id": eid,
            "name": item.name or (state.name if state else None) or item.original_name or eid,
            "device": (device.name_by_user or device.name or "") if device else "",
            "category": probe.category,
            "area_id": area_id or "",
            "area": area.name if area else "",
            "entity_labels": sorted(item.labels),
            "device_labels": sorted(device.labels) if device else [],
            "area_labels": sorted(area.labels) if area else [],
            "manual_reason": manual_reason,
            "telemetry": not manual_reason and eid not in recommended,
        }
        for label_id in (*row["entity_labels"], *row["device_labels"], *row["area_labels"]):
            if label_id not in names:
                label = labels.async_get_label(label_id)
                names[label_id] = label.name if label else label_id
        # A renamed/replaced channel or changed parent/label must be reviewed again.
        version = json.dumps([item.id, item.device_id, row], sort_keys=True)
        row["revision"] = hashlib.sha256(version.encode()).hexdigest()
        channels.append(row)
    return {"channels": channels, "labels": names, "kept": len(exposed)}


@websocket_api.websocket_command({"type": "sber_mqtt_bridge/list_selection"})
@websocket_api.async_response
@requires_entry
async def ws_list_selection(
    hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any], entry: ConfigEntry
) -> None:
    """Return one snapshot for the panel's label, area, domain and all-channel filters."""
    connection.send_result(msg["id"], _selection(hass, entry))


@websocket_api.websocket_command(
    {
        vol.Required("type"): "sber_mqtt_bridge/add_selection",
        vol.Required("selection"): vol.All({WS_ENTITY_ID: vol.Match(r"^[0-9a-f]{64}$")}, vol.Length(min=1)),
    }
)
@websocket_api.async_response
@requires_entry
async def ws_add_selection(
    hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any], entry: ConfigEntry
) -> None:
    """Check all pending rows against HA before making a single additive edit."""
    selected = msg["selection"]
    pending = set(selected).difference(entry.options.get(CONF_EXPOSED_ENTITIES, []))
    if pending:
        rows = _selection(hass, entry, pending)["channels"]
        revisions = {row["entity_id"]: row["revision"] for row in rows}
        if any(revisions.get(eid) != selected[eid] for eid in pending):
            connection.send_error(msg["id"], "selection_changed", "Review the updated list of channels")
            return
    connection.send_result(msg["id"], add_entities(hass, entry, selected))
