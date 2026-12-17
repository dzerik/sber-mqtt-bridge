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
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import label_registry as lr

from ..const import CONF_ENTITY_TYPE_OVERRIDES, CONF_EXPOSED_ENTITIES, CONF_LABEL_RULES
from ..device_grouper import CROSS_DEVICE_EXCLUDED_ROLES, effective_device_class, pick_role_match
from ..devices.base_entity import BaseEntity, resolve_link_role
from ..entity_selection import SelectionCatalog
from ..sber_entity_map import SUPPORTED_DOMAINS, build_probe_entity
from ._common import WS_ENTITY_ID, requires_entry
from .entities import add_entities


def _revision(item: er.RegistryEntry, values: dict[str, Any]) -> str:
    """Identify a registry entry and the details the user reviewed, independent of live readings."""
    version = json.dumps([item.id, item.device_id, values], sort_keys=True)
    return hashlib.sha256(version.encode()).hexdigest()


class _Companions:
    """Index unused readings once per snapshot, including non-exportable battery and energy sensors."""

    def __init__(self) -> None:
        self.rows: dict[str, dict[str, Any]] = {}
        self._native: dict[tuple[str, str], list[er.RegistryEntry]] = {}
        self._devices: dict[str, set[str]] = {}

    def add(self, item: er.RegistryEntry, role: str, display: dict[str, Any]) -> None:
        """Index an enabled reading with its HA device and resolved role."""
        if not item.device_id:
            return
        candidate = {**display, "role": role}
        candidate["revision"] = _revision(item, candidate)
        self.rows[item.entity_id] = candidate
        self._native.setdefault((item.device_id, role), []).append(item)
        self._devices.setdefault(role, set()).add(item.device_id)

    def slots(self, item: er.RegistryEntry, probe: BaseEntity) -> dict[str, Any]:
        """Offer native readings first, with external choices only when the category allows them.

        Args:
            item: The exact primary channel, including its device ID.
            probe: Actual automatic or overridden entity class used by the loader.

        Returns:
            Each available or required role with an unambiguous native suggestion, if any.
        """
        slots = {}
        for accepted in probe.LINKABLE_ROLES:
            role = accepted.role
            siblings = self._native.get((item.device_id or "", role), [])
            candidates = [s for s in siblings if s.entity_id != item.entity_id]
            required = role in probe.REQUIRED_LINK_ROLES
            origins = self._devices.get(role)
            external = bool(
                item.device_id
                and not candidates
                and role not in CROSS_DEVICE_EXCLUDED_ROLES
                and origins
                and (len(origins) > 1 or item.device_id not in origins)
            )
            if not (candidates or required or external):
                continue
            chosen = pick_role_match(item.entity_id, candidates)
            slots[role] = {
                "native": [s.entity_id for s in candidates],
                "suggested": chosen.entity_id if chosen else None,
                "external": external,
                "required": required,
            }
        return slots


def _selection(hass: HomeAssistant, entry: ConfigEntry, requested: set[str] | None = None) -> dict[str, Any]:
    """Describe new supported channels, without exposing full HA registry entries.

    Args:
        hass: Home Assistant instance.
        entry: Current bridge settings.
        requested: Only build these rows when checking a submission.

    Returns:
        New channels, used label names and the size of the saved export.
    """
    catalog = SelectionCatalog.from_options(hass, entry.options)
    exposed = catalog.exposed
    overrides = entry.options.get(CONF_ENTITY_TYPE_OVERRIDES, {})
    recommended = catalog.bulk(SUPPORTED_DOMAINS).additions
    devices = dr.async_get(hass)
    areas = ar.async_get(hass)
    labels = lr.async_get(hass)
    names: dict[str, str] = {}
    companions = _Companions()
    channels = []
    primaries = []
    for item in catalog.entries:
        eid = item.entity_id
        if eid in exposed:
            continue
        role = resolve_link_role(item.domain, effective_device_class(item))
        primary = item.domain in SUPPORTED_DOMAINS and (requested is None or eid in requested)
        if not primary and not role:
            continue
        device = devices.async_get(item.device_id) if item.device_id else None
        area_id = item.area_id or (device.area_id if device else None)
        area = areas.async_get_area(area_id) if area_id else None
        state = hass.states.get(eid)
        display = {
            "name": item.name or (state.name if state else None) or item.original_name or eid,
            "device_id": item.device_id,
            "device": (device.name_by_user or device.name or "") if device else "",
            "area": area.name if area else "",
        }
        if role and device:
            companions.add(item, role, display)
        if not primary:
            continue
        probe = build_probe_entity(item, overrides.get(eid), hass=hass)
        if probe is None:
            continue
        manual_reason = catalog.manual_reason(item)
        row: dict[str, Any] = {
            **display,
            "entity_id": eid,
            "platform": item.platform,
            "category": probe.category,
            "area_id": area_id or "",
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
        row["revision"] = _revision(item, row)
        primaries.append((item, probe, row))

    for item, probe, row in primaries:
        row["link_slots"] = companions.slots(item, probe)
        channels.append(row)
    return {"channels": channels, "labels": names, "kept": len(exposed), "companions": companions.rows}


@websocket_api.websocket_command({"type": "sber_mqtt_bridge/list_selection"})
@websocket_api.async_response
@requires_entry
async def ws_list_selection(
    hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any], entry: ConfigEntry
) -> None:
    """Return one snapshot for the panel's label, area, domain and all-channel filters."""
    result = _selection(hass, entry)
    result["rule_count"] = len(entry.options.get(CONF_LABEL_RULES, {}).get("labels", ()))
    connection.send_result(msg["id"], result)


def _checked_links(
    snapshot: dict[str, Any], selection: dict[str, str], links: dict[str, dict[str, str]], pending: set[str]
) -> dict[str, dict[str, str]] | None:
    """Resolve reviewed sensor IDs back to roles using only the fresh HA snapshot.

    Args:
        snapshot: Current available primaries, slots and companion readings.
        selection: Reviewed primary IDs and revisions.
        links: Companion ID/revision pairs per primary.
        pending: Requested IDs which have not already been exported.

    Returns:
        New role mappings, or None to reject the whole stale or conflicting selection.
    """
    if not links.keys() <= selection.keys():
        return None
    rows = {row["entity_id"]: row for row in snapshot["channels"]}
    used = set(selection)
    resolved: dict[str, dict[str, str]] = {}
    for eid in pending:
        row = rows.get(eid)
        if not row or row["revision"] != selection[eid]:
            return None
        slots = row["link_slots"]
        roles: dict[str, str] = {}
        for sensor, revision in links.get(eid, {}).items():
            candidate = snapshot["companions"].get(sensor)
            if sensor in used or not candidate or candidate["revision"] != revision:
                return None
            role = candidate["role"]
            slot = slots.get(role)
            if not slot or role in roles:
                return None
            if sensor not in slot["native"] and not (slot["external"] and candidate["device_id"] != row["device_id"]):
                return None
            roles[role] = sensor
            used.add(sensor)
        if any(slot["required"] and role not in roles for role, slot in slots.items()):
            return None
        resolved[eid] = roles
    return resolved


_REVISIONS = {WS_ENTITY_ID: vol.Match(r"^[0-9a-f]{64}$")}
"""Entity ID to the revision present in the panel's review."""


@websocket_api.websocket_command(
    {
        vol.Required("type"): "sber_mqtt_bridge/add_selection",
        vol.Required("selection"): vol.All(_REVISIONS, vol.Length(min=1)),
        vol.Optional("links"): {WS_ENTITY_ID: _REVISIONS},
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
    resolved = None
    if pending:
        snapshot = _selection(hass, entry, pending)
        resolved = _checked_links(snapshot, selected, msg.get("links", {}), pending)
        if resolved is None:
            connection.send_error(msg["id"], "selection_changed", "Review the updated channels and linked sensors")
            return
    connection.send_result(msg["id"], add_entities(hass, entry, selected, links=resolved if "links" in msg else None))
