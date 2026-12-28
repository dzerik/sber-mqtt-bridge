"""Identify saved export references that Home Assistant can no longer resolve."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import voluptuous as vol
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er

from ..const import CONF_ENTITY_LINKS, CONF_PAUSED_ENTITIES
from ..publication import active_entity_ids
from ._common import WS_ENTITY_ID

# Only compare a snapshot to fresh data. Never copy it into entry.options.
ISSUE_SCHEMA = vol.Schema(
    {
        vol.Required("kind"): vol.In(("missing_entity", "missing_link", "paused")),
        vol.Required("entity_id"): WS_ENTITY_ID,
        vol.Required("name"): str,
        vol.Required("room"): str,
        vol.Required("links"): {str: WS_ENTITY_ID},
        vol.Optional("last"): bool,
        vol.Optional("absent"): bool,
        vol.Optional("missing_roles"): [str],
        vol.Optional("role"): str,
        vol.Optional("linked_id"): WS_ENTITY_ID,
    }
)


def export_issues(hass: HomeAssistant, options: Mapping[str, Any], *, paused: bool = False) -> list[dict[str, Any]]:
    """Compare the saved selection with HA, including devices absent from the live bridge."""
    selected = options.get(CONF_PAUSED_ENTITIES, []) if paused else active_entity_ids(options)
    if not selected:
        return []
    registry = er.async_get(hass)
    links = options.get(CONF_ENTITY_LINKS, {})
    labels = options.get("redefinitions", {})

    def missing(entity_id: str) -> bool:
        # Either source suffices, even during startup or while unavailable.
        return registry.async_get(entity_id) is None and hass.states.get(entity_id) is None

    issues: list[dict[str, Any]] = []
    for entity_id in selected:
        roles = links.get(entity_id, {})
        absent = missing(entity_id)
        if not paused and not roles and not absent:
            continue
        label = labels.get(entity_id, {})
        state = hass.states.get(entity_id)
        owner = {
            "entity_id": entity_id,
            "name": label.get("name") or (state.name if state else ""),
            "room": label.get("room") or "",
            "links": dict(roles),
        }
        missing_roles = [role for role, linked_id in roles.items() if missing(linked_id)]
        if paused:
            issues.append({**owner, "kind": "paused", "absent": absent, "missing_roles": missing_roles})
        elif absent:
            # One decision covers the owner and all of its links.
            issues.append(
                {**owner, "kind": "missing_entity", "last": len(selected) == 1, "missing_roles": missing_roles}
            )
        else:
            issues.extend(
                {**owner, "kind": "missing_link", "role": role, "linked_id": roles[role]} for role in missing_roles
            )
    return issues
