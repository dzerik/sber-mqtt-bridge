"""Status, republish, devices, device_detail, publish-one, related-sensors commands."""

from __future__ import annotations

import logging
from typing import Any

import voluptuous as vol
from homeassistant.components import websocket_api
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import label_registry as lr

from ..conflict import detect_conflicts
from ..const import CONF_EXPOSED_ENTITIES, CONF_HUB_AUTO_PARENT, CONF_LABEL_RULES, CONF_SBER_LOGIN, SETTINGS_DEFAULTS
from ..message_logger import last_error_moment, parse_sber_error
from ..publication import active_entity_ids
from ._common import (  # noqa: F401 — get_bridge re-exported for test patching
    WS_ENTITY_ID,
    get_bridge,
    get_config_entry,
    requires_bridge,
)
from .export_issues import export_issues

_LOGGER = logging.getLogger(__name__)


@websocket_api.websocket_command({vol.Required("type"): "sber_mqtt_bridge/capabilities"})
@callback
def ws_capabilities(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    """Describe the local administration API, including when MQTT is offline.

    Args:
        hass: Home Assistant instance.
        connection: Authenticated administrator WebSocket.
        msg: Request carrying the response ID.
    """
    ready = get_config_entry(hass) is not None
    connection.send_result(
        msg["id"],
        {"version": 1, "ready": ready, "features": ["bridge", "diagnostics"] if ready else []},
    )


@websocket_api.websocket_command(
    {
        vol.Required("type"): "sber_mqtt_bridge/devices",
    }
)
@websocket_api.async_response
@requires_bridge
async def ws_get_devices(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: dict[str, Any],
    bridge: Any,
) -> None:
    """Get all exposed Sber devices with their states."""
    devices: list[dict[str, Any]] = []
    links = bridge.entity_links
    rules = bridge.config_entry.options.get(CONF_LABEL_RULES)
    for eid, entity in bridge.entities.items():
        device_data: dict[str, Any] = {
            "entity_id": eid,
            "sber_category": entity.category,
            "features": entity.get_final_features_list(),
            "name": entity.name,
            "room": entity.effective_room,
            "is_online": entity.is_online,
            "state": entity.state,
            "is_filled": entity.is_filled_by_state,
        }
        if eid in links:
            device_data["linked_entities"] = links[eid]
        if rules:
            device_data["manual"] = eid not in rules["automatic"]
            device_data["export_labels"] = [
                label.name if (label := lr.async_get(hass).async_get_label(key)) else key
                for key in rules["sources"].get(eid, [])
            ]
        devices.append(device_data)

    enabled_ids = set(bridge.enabled_entity_ids)
    acknowledged_all = bridge.stats.get("acknowledged_entities", [])
    acknowledged = [eid for eid in acknowledged_all if eid in enabled_ids]
    unacknowledged = bridge.unacknowledged_entities
    # Survives restarts, unlike the acknowledgement mark — see
    # SberBridge.cloud_known_entities and issue #57.
    cloud_known = bridge.cloud_known_entities
    never_confirmed = bridge.never_confirmed_entities
    known_set = set(cloud_known)
    acknowledged_set = set(acknowledged)
    for device_data in devices:
        eid = device_data["entity_id"]
        device_data["cloud_known"] = eid in known_set
        device_data["acknowledged"] = eid in acknowledged_set

    connection.send_result(
        msg["id"],
        {
            "devices": devices,
            "total": len(enabled_ids),
            "acknowledged_count": len(acknowledged),
            "unacknowledged_count": len(unacknowledged),
            "unacknowledged": unacknowledged,
            "cloud_known_count": len(cloud_known),
            "never_confirmed_count": len(never_confirmed),
            "never_confirmed": never_confirmed,
        },
    )


@websocket_api.websocket_command(
    {
        vol.Required("type"): "sber_mqtt_bridge/status",
    }
)
@websocket_api.async_response
@requires_bridge
async def ws_get_status(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: dict[str, Any],
    bridge: Any,
) -> None:
    """Get bridge connection status and statistics."""
    from ..sber_protocol import VERSION

    location = hass.config.location_name or "Мой дом"
    entry = get_config_entry(hass)
    # Same default as sber_publisher — the panel must show what the
    # bridge actually does (issue #44: defaults had drifted apart).
    auto_parent_default = SETTINGS_DEFAULTS[CONF_HUB_AUTO_PARENT]
    auto_parent = entry.options.get(CONF_HUB_AUTO_PARENT, auto_parent_default) if entry else auto_parent_default

    # Compute health score
    stats = bridge.stats
    phase = bridge.connection_phase
    # Read from the phase rather than a separate flag: the phase is the one
    # answer every surface (sensor, system health, panel) shows, so the
    # flag below can never contradict it.
    auth_failed = phase == "auth_failed"
    unack = bridge.unacknowledged_entities
    # Health must not degrade just because Home Assistant restarted: the
    # acknowledgement mark is per-session, so `unack` holds everything for
    # a while after every boot (issue #57).  Only entities the cloud has
    # never once been seen to know are a real problem.
    never_confirmed = bridge.never_confirmed_entities
    options = entry.options if entry else {}
    missing = export_issues(hass, options)
    issues: list[str] = []
    if missing:
        issues.append(f"{len(missing)} missing export reference(s)")
    if never_confirmed:
        issues.append(f"{len(never_confirmed)} entities never confirmed by Sber")
    if stats.get("errors_from_sber", 0) > 0:
        issues.append(f"{stats['errors_from_sber']} Sber error(s)")
    if stats.get("publish_errors", 0) > 0:
        issues.append(f"{stats['publish_errors']} publish error(s)")
    if auth_failed:
        # "disconnected" alone reads like a network problem that fixes
        # itself; this one needs the user to enter a new password.
        issues.append("MQTT login or password rejected by Sber")
    elif not bridge.is_connected:
        issues.append("disconnected")
    conflicts = detect_conflicts(hass, entry.data.get(CONF_SBER_LOGIN) if entry else None)
    if conflicts:
        issues.append(f"{len(conflicts)} other Sber bridge(s) installed")

    # The error counter alone cannot be acted on: "3 Sber errors" reads the
    # same whether the credentials are wrong (403) or the cloud was briefly
    # down (503).  The decoded code says which of the two it was — and the
    # moment says whether it is still true, because `last_error_detail` is
    # never cleared once written.
    last_error = parse_sber_error(stats.get("last_error_detail", ""))
    if last_error is not None:
        last_error = {**last_error, **last_error_moment(bridge.message_log)}

    if not bridge.is_connected:
        health_score = "unhealthy"
    elif missing or never_confirmed or conflicts or stats.get("errors_from_sber", 0) > 0:
        health_score = "degraded"
    else:
        health_score = "healthy"

    connection.send_result(
        msg["id"],
        {
            "connected": bridge.is_connected,
            "phase": phase,
            "auth_failed": auth_failed,
            "connection_error": bridge.connection_error,
            "stats": stats,
            "last_error": last_error,
            "configured_count": len(options.get(CONF_EXPOSED_ENTITIES, [])),
            "export_issues": missing,
            "active_count": len(active_entity_ids(options)),
            "paused_entities": export_issues(hass, options, paused=True),
            "entities_count": bridge.entities_count,
            "unacknowledged": unack,
            "cloud_known": bridge.cloud_known_entities,
            "never_confirmed": never_confirmed,
            "version": VERSION,
            "conflicts": [c.as_dict() for c in conflicts],
            "health": {
                "score": health_score,
                "issues": issues,
            },
            "hub": {
                "id": "root",
                "name": "Home Assistant Bridge",
                "home": location,
                "room": location,
                "version": VERSION,
                "is_online": bridge.is_connected,
                "children_count": len(bridge.enabled_entity_ids),
                "auto_parent_id": auto_parent,
            },
        },
    )


@websocket_api.websocket_command(
    {
        vol.Required("type"): "sber_mqtt_bridge/republish",
    }
)
@websocket_api.async_response
@requires_bridge
async def ws_republish(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: dict[str, Any],
    bridge: Any,
) -> None:
    """Force republish device config to Sber cloud."""
    await bridge.async_republish_config()
    connection.send_result(msg["id"], {"success": True})


@websocket_api.websocket_command(
    {
        vol.Required("type"): "sber_mqtt_bridge/related_sensors",
        vol.Required("entity_id"): WS_ENTITY_ID,
    }
)
@websocket_api.async_response
async def ws_related_sensors(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: dict[str, Any],
) -> None:
    """Find sensors related to entity by shared device_id."""
    entity_reg = er.async_get(hass)
    entry = entity_reg.async_get(msg["entity_id"])
    if not entry or not entry.device_id:
        connection.send_result(msg["id"], {"sensors": []})
        return

    sensors: list[dict[str, Any]] = []
    for e in entity_reg.entities.values():
        if e.device_id == entry.device_id and e.entity_id != msg["entity_id"]:
            domain = e.entity_id.split(".")[0]
            if domain == "sensor":
                sensors.append(
                    {
                        "entity_id": e.entity_id,
                        "device_class": e.original_device_class or "",
                        "name": e.name or e.original_name or e.entity_id,
                    }
                )

    connection.send_result(msg["id"], {"sensors": sensors})


@websocket_api.websocket_command(
    {
        vol.Required("type"): "sber_mqtt_bridge/publish_one_status",
        vol.Required("entity_id"): WS_ENTITY_ID,
    }
)
@websocket_api.async_response
@requires_bridge
async def ws_publish_one_status(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: dict[str, Any],
    bridge: Any,
) -> None:
    """Publish the current state of a single entity to Sber cloud."""
    await bridge.async_publish_entity_status(msg["entity_id"])
    connection.send_result(msg["id"], {"success": True})


def _section_overview(entity: Any, resolved_room: str) -> dict[str, Any]:
    """Return the base entity overview block."""
    return {
        "entity_id": entity.entity_id,
        "name": entity.name,
        "sber_category": entity.category,
        "features": entity.get_final_features_list(),
        "room": resolved_room,
        "is_online": entity.is_online,
        "is_filled": entity.is_filled_by_state,
        "state": entity.state,
    }


def _section_sber_states(entity: Any) -> list[dict[str, Any]]:
    """Build the Sber current-state list; empty list on failure."""
    try:
        sber_state = entity.to_sber_current_state()
        states: list[dict[str, Any]] = sber_state.get(entity.entity_id, {}).get("states", [])
    except (RuntimeError, TypeError, ValueError):
        return []
    else:
        return states


def _section_sber_model(entity: Any) -> dict[str, Any]:
    """Build the Sber device-config model block; empty dict on failure."""
    try:
        sber_config = entity.to_sber_state()
        model: dict[str, Any] = sber_config.get("model", {})
    except (RuntimeError, TypeError, ValueError):
        return {}
    else:
        return model


def _section_ha_state(hass: HomeAssistant, entity_id: str) -> dict[str, Any]:
    """Return HA state + attributes (or None/empty if entity missing)."""
    ha_state = hass.states.get(entity_id)
    if ha_state is None:
        return {"ha_state": None, "ha_attributes": {}}
    return {
        "ha_state": ha_state.state,
        "ha_attributes": dict(ha_state.attributes),
    }


def _section_device_info(entry: Any, device_reg: Any, area_reg: Any) -> dict[str, Any] | None:
    """Return HA device-registry info, or None if no device linked."""
    device = device_reg.async_get(entry.device_id) if entry and entry.device_id else None
    if device is None:
        return None
    area_obj = area_reg.async_get_area(device.area_id) if device.area_id else None
    resolved_device_area = area_obj.name if area_obj else (device.area_id or "")
    return {
        "name": device.name_by_user or device.name,
        "manufacturer": device.manufacturer,
        "model": device.model,
        "sw_version": device.sw_version,
        "hw_version": device.hw_version,
        "area_id": resolved_device_area,
    }


def _friendly_name(linked_state: Any, linked_entry: Any, linked_id: str) -> str:
    """Resolve a friendly_name for a linked entity (3-way fallback)."""
    if linked_state is not None:
        name: str = linked_state.attributes.get("friendly_name", linked_id)
        return name
    if linked_entry is not None:
        return linked_entry.name or linked_entry.original_name or linked_id
    return linked_id


def _section_linked_entities(
    bridge: Any,
    entity_id: str,
    hass: HomeAssistant,
    entity_reg: Any,
) -> list[dict[str, Any]]:
    """Return the linked-sensor detail list (or empty if no links)."""
    links = bridge.entity_links.get(entity_id, {})
    if not links:
        return []
    out: list[dict[str, Any]] = []
    for role, linked_id in links.items():
        linked_state = hass.states.get(linked_id)
        linked_entry = entity_reg.async_get(linked_id)
        out.append(
            {
                "role": role,
                "entity_id": linked_id,
                "friendly_name": _friendly_name(linked_state, linked_entry, linked_id),
                "state": linked_state.state if linked_state else None,
                "device_class": (linked_entry.original_device_class if linked_entry else None),
            }
        )
    return out


def _section_entity_options(entity: Any) -> tuple[str, dict[str, Any]] | None:
    """Return the per-entity option block and the key to report it under.

    Lets the panel render a device's own settings — a gate's contact
    polarity and timers, a kettle's operation modes — only for entities
    that actually have them.  Both the block key and its contents come
    from the device class (``ENTITY_OPTIONS_BLOCK`` /
    ``entity_options_state``), so a new option set needs no change here.

    Every key the matching panel form reads must be present in the
    block: a form submits all of its fields at once, so a control left
    without a value (because the backend never reported one) would reset
    the stored option the next time the user touches its neighbour.

    Args:
        entity: Loaded Sber entity.

    Returns:
        ``(block_key, values)``, or ``None`` for a device class that
        declares no options.
    """
    if not entity.supports_entity_options:
        return None
    state = entity.entity_options_state()
    if not state:
        return None
    return entity.ENTITY_OPTIONS_BLOCK, state


def _missing_required_links(bridge: Any, entity_id: str, entity: Any) -> list[str]:
    """Return the required link roles this device still has no entity for.

    Composite devices (the impulse gate) publish a fabricated state
    without their companion sensor.  The wizard refuses to create one,
    but assigning the category by hand through ``set_override`` bypasses
    that check — so the dialog has to warn instead of showing a device
    that reports "closed" forever.

    Args:
        bridge: Active bridge (read for its link map).
        entity_id: Primary entity identifier.
        entity: Loaded Sber entity.

    Returns:
        Unmapped role names, empty list when the device is complete.
    """
    required: tuple[str, ...] = getattr(entity, "REQUIRED_LINK_ROLES", ())
    if not required:
        return []
    linked = bridge.entity_links.get(entity_id, {})
    return [role for role in required if role not in linked]


@websocket_api.websocket_command(
    {
        vol.Required("type"): "sber_mqtt_bridge/device_detail",
        vol.Required("entity_id"): WS_ENTITY_ID,
    }
)
@websocket_api.async_response
@requires_bridge
async def ws_device_detail(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: dict[str, Any],
    bridge: Any,
) -> None:
    """Get full detail for a single Sber device."""
    entity_id: str = msg["entity_id"]
    entity = bridge.entities.get(entity_id)
    if entity is None:
        connection.send_error(msg["id"], "not_found", f"Entity {entity_id} not in bridge")
        return

    entity_reg = er.async_get(hass)
    device_reg = dr.async_get(hass)
    area_reg = ar.async_get(hass)
    entry = entity_reg.async_get(entity_id)

    raw_area = entity.effective_room
    area_obj = area_reg.async_get_area(raw_area) if raw_area else None
    resolved_room = area_obj.name if area_obj else raw_area

    result: dict[str, Any] = {
        **_section_overview(entity, resolved_room),
        "sber_states": _section_sber_states(entity),
        "sber_model": _section_sber_model(entity),
        **_section_ha_state(hass, entity_id),
        # Always present (empty list == healthy) so the panel can render
        # the warning banner without probing for the key.
        "missing_required_links": _missing_required_links(bridge, entity_id, entity),
    }

    device_info = _section_device_info(entry, device_reg, area_reg)
    if device_info is not None:
        result["device_info"] = device_info

    linked = _section_linked_entities(bridge, entity_id, hass, entity_reg)
    if linked:
        result["linked_entities"] = linked

    redefs = bridge.redefinitions.get(entity_id)
    if redefs:
        result["redefinitions"] = redefs

    options_block = _section_entity_options(entity)
    if options_block is not None:
        block_key, values = options_block
        result[block_key] = values

    connection.send_result(msg["id"], result)
