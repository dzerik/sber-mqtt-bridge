"""Device-centric wizard WebSocket commands (v1.26.0).

Replaces the legacy entity-first ``ws_add_device_wizard`` /
``ws_suggest_links`` / ``ws_get_available_entities`` / ``ws_bulk_add``
pipeline with a type-first flow:

1. ``sber_mqtt_bridge/list_categories`` — Step 1 grid data
2. ``sber_mqtt_bridge/list_devices_for_category`` — Step 2 device list
3. ``sber_mqtt_bridge/add_ha_device`` — Step 3 atomic add

See ``docs/DEVICE_WIZARD_PLAN.md`` §2.3 for the contract + edge cases.
"""

from __future__ import annotations

import logging
from typing import Any

import voluptuous as vol
from homeassistant.components import websocket_api
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import device_registry as dr

from ..const import (
    CONF_ENTITY_LINKS,
    CONF_ENTITY_TYPE_OVERRIDES,
    CONF_EXPOSED_ENTITIES,
)
from ..device_grouper import HaDeviceGrouper
from ..devices.base_entity import resolve_link_role
from ..entity_defaults import apply_new_sensor_defaults
from ..entity_selection import available_for_export, linked_entity_ids
from ..linking import effective_device_class
from ..sber_entity_map import (
    CATEGORY_DOMAIN_MAP,
    CATEGORY_GROUPS,
    CATEGORY_UI_META,
    climate_device_class,
    create_sber_entity,
)
from ._common import (
    OVERRIDABLE_CATEGORIES,
    WS_ENTITY_ID,
    WS_ENTITY_IDS,
    apply_entity_changes,
    get_bridge,
    get_config_entry,
    requires_entry,
)

_LOGGER = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Command 1: list_categories
# ---------------------------------------------------------------------------


@websocket_api.websocket_command({vol.Required("type"): "sber_mqtt_bridge/list_categories"})
@callback
def ws_list_categories(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: dict[str, Any],
) -> None:
    """Return the Sber category registry for wizard Step 1.

    Serializes :data:`CATEGORY_DOMAIN_MAP` + :data:`CATEGORY_UI_META` +
    :data:`CATEGORY_GROUPS` into a single frontend-friendly payload.

    Only categories with ``CategoryUiMeta.user_selectable=True`` end up
    in the ``categories`` list — internal subcategories like
    ``sensor_humidity`` are filtered out (users pick a parent category
    and classification picks the subcategory at add time).
    """
    categories: list[dict[str, Any]] = []
    for cat_id, spec in CATEGORY_DOMAIN_MAP.items():
        meta = CATEGORY_UI_META.get(cat_id)
        if meta is None or not meta.user_selectable:
            continue
        categories.append(
            {
                "id": cat_id,
                "group": meta.group,
                "icon": meta.icon,
                "label": meta.label_key,
                "domains": list(spec.domains),
                "device_classes": (list(spec.device_classes) if spec.device_classes else None),
                "preferred_rank": spec.preferred_rank,
            }
        )
    categories.sort(key=lambda c: (c["group"], c["preferred_rank"], c["label"]))

    connection.send_result(
        msg["id"],
        {
            "categories": categories,
            "groups": [{"id": group_id, "label": label} for group_id, label in CATEGORY_GROUPS],
        },
    )


# ---------------------------------------------------------------------------
# Command 2: list_devices_for_category
# ---------------------------------------------------------------------------


@websocket_api.websocket_command(
    {
        vol.Required("type"): "sber_mqtt_bridge/list_devices_for_category",
        vol.Required("category"): vol.In(OVERRIDABLE_CATEGORIES),
    }
)
@websocket_api.async_response
async def ws_list_devices_for_category(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: dict[str, Any],
) -> None:
    """List HA devices whose primary entity promotes to the given category."""
    category: str = msg["category"]
    if category not in CATEGORY_DOMAIN_MAP:
        connection.send_error(msg["id"], "unknown_category", f"Sber category {category!r} is not registered")
        return

    entry = get_config_entry(hass)
    exposed: set[str] = set(entry.options.get(CONF_EXPOSED_ENTITIES, [])) if entry else set()
    if entry:
        # Keep linked sensors visible as part of their device, never as new primaries.
        exposed.update(linked_entity_ids(entry.options))
    grouper = HaDeviceGrouper(hass, exposed_ids=exposed)
    groups = grouper.list_for_category(category)

    serialized = [group.to_dict() for group in groups]
    exposed_count = sum(1 for g in groups if g.already_exposed)
    connection.send_result(
        msg["id"],
        {
            "category": category,
            "devices": serialized,
            "summary": {
                "total": len(serialized),
                "already_exposed": exposed_count,
                "unexposed": len(serialized) - exposed_count,
            },
        },
    )


# ---------------------------------------------------------------------------
# Command 3: add_ha_device
# ---------------------------------------------------------------------------


class _AddDeviceError(Exception):
    """Raised by ws_add_ha_device helpers to signal a user-facing validation
    failure. The handler converts ``code`` / ``detail`` to a structured WS error.
    """

    def __init__(self, code: str, detail: str) -> None:
        super().__init__(detail)
        self.code = code
        self.detail = detail


def _validate_primary(
    hass: HomeAssistant,
    msg: dict[str, Any],
    entity_reg: Any,
) -> tuple[Any, Any, set[str]]:
    """Resolve and validate the primary entity for an add_ha_device request.

    Returns:
        ``(primary_entry, primary_sber_entity, accepted_role_names)``.

    Raises:
        _AddDeviceError: when category is unknown, entity isn't in
            the registry, doesn't belong to the requested device, or
            cannot be promoted to the requested Sber category.
    """
    category: str = msg["category"]
    spec = CATEGORY_DOMAIN_MAP.get(category)
    if spec is None:
        raise _AddDeviceError("unknown_category", f"Sber category {category!r} is not registered")

    primary_id: str = msg["primary_entity_id"]
    primary_entry = entity_reg.async_get(primary_id)
    if primary_entry is None:
        raise _AddDeviceError("primary_not_found", f"Entity {primary_id} not in registry")
    if not available_for_export(primary_entry, dr.async_get(hass)):
        raise _AddDeviceError("primary_unavailable", f"Entity {primary_id} can no longer be exported")

    device_id: str = msg["device_id"]
    # Orphan entities (no device_id, e.g. SmartIR) use entity_id as device_id
    is_orphan = primary_entry.device_id is None and device_id == primary_id
    if not is_orphan and primary_entry.device_id != device_id:
        raise _AddDeviceError(
            "primary_device_mismatch",
            f"Entity {primary_id} does not belong to device {device_id}",
        )

    if not spec.matches(primary_entry.domain, effective_device_class(primary_entry)):
        raise _AddDeviceError(
            "primary_category_mismatch",
            f"Entity {primary_id} cannot be promoted to category {category!r}",
        )

    primary_sber = create_sber_entity(
        primary_id,
        {
            "entity_id": primary_entry.entity_id,
            "original_device_class": effective_device_class(primary_entry),
            "device_id": primary_entry.device_id,
            "name": primary_entry.name or primary_entry.original_name or primary_id,
            "original_name": primary_entry.original_name,
            "platform": primary_entry.platform,
            "unique_id": primary_entry.unique_id,
        },
        sber_category=category,
    )
    accepted_role_names = {r.role for r in primary_sber.LINKABLE_ROLES} if primary_sber is not None else set()
    return primary_entry, primary_sber, accepted_role_names


def _resolve_role_mapping(
    linked_entity_ids: list[str],
    entity_reg: Any,
    accepted_role_names: set[str],
    category: str,
) -> dict[str, str]:
    """Resolve linked entities to ``role -> entity_id`` for the primary's category.

    Raises:
        _AddDeviceError: when a linked entity is missing, its role isn't
            accepted by the primary's category, or two linked entities
            claim the same role.
    """
    role_mapping: dict[str, str] = {}
    for linked_id in linked_entity_ids:
        linked_entry = entity_reg.async_get(linked_id)
        if linked_entry is None:
            raise _AddDeviceError("linked_not_found", f"Entity {linked_id} not in registry")
        link_role = resolve_link_role(linked_entry.domain, effective_device_class(linked_entry))
        if not link_role or link_role not in accepted_role_names:
            raise _AddDeviceError(
                "linked_role_not_accepted",
                f"Entity {linked_id} does not map to a role accepted by {category}",
            )
        if link_role in role_mapping:
            raise _AddDeviceError(
                "role_conflict",
                f"Two linked entities claim role {link_role!r}",
            )
        role_mapping[link_role] = linked_id
    return role_mapping


def _validate_required_roles(
    primary_sber: Any,
    role_mapping: dict[str, str],
    category: str,
) -> None:
    """Ensure every :attr:`BaseEntity.REQUIRED_LINK_ROLES` role is mapped.

    Composite devices (issue #53's impulse gate) cannot publish a truthful
    state without their companion sensor — an impulse relay alone would
    report a fabricated position.  Refusing the add is better than
    creating a half-broken Sber device the user has to debug later.

    Categories whose primary class declares no required roles (all of
    them except the impulse gate, including the ``cover``-based gate) are
    unaffected.

    Args:
        primary_sber: Instantiated primary Sber entity, or ``None`` when
            the category could not be resolved.
        role_mapping: Resolved ``role → entity_id`` mapping.
        category: Sber category being added (for the error message).

    Raises:
        _AddDeviceError: When a required role has no linked entity.
    """
    if primary_sber is None:
        return
    missing = [role for role in primary_sber.REQUIRED_LINK_ROLES if role not in role_mapping]
    if not missing:
        return
    raise _AddDeviceError(
        "missing_required_role",
        f"Category {category!r} requires linked entities for role(s): {', '.join(missing)}",
    )


def _build_options_patch(
    existing_options: dict,
    primary_id: str,
    category: str,
    role_mapping: dict[str, str],
    name: str,
    room: str,
) -> dict:
    """Build the updated ConfigEntry options dict for an add_ha_device request.

    Pure function — no HA side-effects. Suitable for unit testing.
    """
    new_options = dict(existing_options)

    exposed: list[str] = list(new_options.get(CONF_EXPOSED_ENTITIES, []))
    if primary_id not in exposed:
        exposed.append(primary_id)
    new_options[CONF_EXPOSED_ENTITIES] = exposed

    overrides: dict[str, str] = dict(new_options.get(CONF_ENTITY_TYPE_OVERRIDES, {}))
    overrides[primary_id] = category
    new_options[CONF_ENTITY_TYPE_OVERRIDES] = overrides

    all_links: dict[str, dict] = dict(new_options.get(CONF_ENTITY_LINKS, {}))
    if role_mapping:
        all_links[primary_id] = role_mapping
    else:
        all_links.pop(primary_id, None)
    new_options[CONF_ENTITY_LINKS] = all_links

    if name or room:
        redefs: dict[str, dict] = dict(new_options.get("redefinitions", {}))
        entity_redef = dict(redefs.get(primary_id, {}))
        if name:
            entity_redef["name"] = name
        if room:
            entity_redef["room"] = room
        redefs[primary_id] = entity_redef
        new_options["redefinitions"] = redefs

    return new_options


@websocket_api.websocket_command(
    {
        vol.Required("type"): "sber_mqtt_bridge/add_ha_device",
        vol.Required("device_id"): str,
        vol.Required("primary_entity_id"): WS_ENTITY_ID,
        vol.Required("category"): vol.In(OVERRIDABLE_CATEGORIES),
        vol.Optional("linked_entity_ids", default=[]): WS_ENTITY_IDS,
        vol.Optional("name"): str,
        vol.Optional("room"): str,
    }
)
@websocket_api.async_response
@requires_entry
async def ws_add_ha_device(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: dict[str, Any],
    entry: Any,
) -> None:
    """Atomically add a HA device to the Sber exposed set.

    Validates the payload, builds a single config-entry options patch
    (exposed_entities + type_overrides + entity_links + redefinitions)
    and applies it to the running bridge without reloading the entry.
    Replaces the legacy ``ws_add_device_wizard`` endpoint.
    """
    from homeassistant.helpers import entity_registry as er

    entity_reg = er.async_get(hass)
    category: str = msg["category"]
    primary_id: str = msg["primary_entity_id"]

    if primary_id in linked_entity_ids(entry.options):
        connection.send_error(msg["id"], "primary_unavailable", f"Entity {primary_id} is already linked")
        return

    try:
        _, primary_sber, accepted_role_names = _validate_primary(hass, msg, entity_reg)
        role_mapping = _resolve_role_mapping(
            list(msg.get("linked_entity_ids", [])),
            entity_reg,
            accepted_role_names,
            category,
        )
        _validate_required_roles(primary_sber, role_mapping, category)
    except _AddDeviceError as err:
        connection.send_error(msg["id"], err.code, err.detail)
        return

    new_options = _build_options_patch(
        entry.options,
        primary_id=primary_id,
        category=category,
        role_mapping=role_mapping,
        name=(msg.get("name") or "").strip(),
        room=(msg.get("room") or "").strip(),
    )
    apply_new_sensor_defaults(hass, entry.options, new_options)
    hass.config_entries.async_update_entry(entry, options=new_options)
    # Keep MQTT connected throughout an interactive multi-device export.
    apply_entity_changes(get_bridge(hass), f"device {primary_id} added in the panel")

    connection.send_result(
        msg["id"],
        {
            "success": True,
            "device_id": msg["device_id"],
            "primary_entity_id": primary_id,
            "category": category,
            "linked_count": len(role_mapping),
        },
    )


# ---------------------------------------------------------------------------
# Command 4: suggest_links (post-add edit flow)
# ---------------------------------------------------------------------------


@websocket_api.websocket_command(
    {
        vol.Required("type"): "sber_mqtt_bridge/suggest_links",
        vol.Required("entity_id"): WS_ENTITY_ID,
        vol.Optional("category"): str,
    }
)
@websocket_api.async_response
async def ws_suggest_links(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: dict[str, Any],
) -> None:
    """Return link candidates for an already-exposed primary entity.

    Used by ``sber-link-dialog`` to let the user re-edit linked sensors
    after a device has been added.  Thin wrapper over
    :class:`HaDeviceGrouper.preview_for_category` that flattens
    ``linked_native`` + ``linked_compatible`` into the legacy
    ``candidates`` list shape the frontend expects.

    Two fields carry the backend's own reading of the situation, on top
    of the ``currently_linked`` state the dialog renders today:

    * ``preselected`` — this candidate is the one suggestion for a role
      that is not linked yet (at most one candidate per role, and none
      at all when the choice would be a guess, see
      :meth:`~..linking.LinkIndex.choice`);
    * ``accepted_roles`` — every role the primary's category takes,
      including roles no candidate was found for.

    ``sber-link-dialog.js`` seeds its checkbox set from
    ``currently_linked`` first and then adds the ``preselected``
    suggestions, and draws one slot per ``accepted_roles`` entry so a
    role whose sensor is disabled or missing is visibly empty instead of
    absent.  A payload without the two fields (an older backend) leaves
    the dialog on ``currently_linked`` alone, which is why neither is
    required reading.
    """
    from homeassistant.helpers import entity_registry as er

    entity_id: str = msg["entity_id"]
    entity_reg = er.async_get(hass)
    primary_entry = entity_reg.async_get(entity_id)
    if not primary_entry or not primary_entry.device_id:
        connection.send_result(msg["id"], {"candidates": [], "allowed_roles": [], "category": ""})
        return

    bridge = get_bridge(hass)
    primary_category = msg.get("category") or ""
    if not primary_category and bridge is not None:
        entity = bridge.entities.get(entity_id)
        if entity is not None:
            primary_category = entity.category
    if not primary_category:
        # Fallback to auto-detect via create_sber_entity
        sber = create_sber_entity(
            entity_id,
            {
                "entity_id": entity_id,
                "original_device_class": (
                    climate_device_class(hass, primary_entry)
                    if primary_entry.domain == "climate"
                    else effective_device_class(primary_entry)
                ),
            },
        )
        primary_category = sber.category if sber is not None else ""
    if primary_category not in CATEGORY_DOMAIN_MAP:
        connection.send_result(msg["id"], {"candidates": [], "allowed_roles": [], "category": primary_category})
        return

    reserved = (
        {linked for bindings in bridge.entity_links.values() for linked in bindings.values()}
        if bridge is not None
        else set()
    )
    grouper = HaDeviceGrouper(hass, exposed_ids=reserved)
    # Pin the primary: on a multi-gang device (a power strip with a power
    # sensor per outlet) the grouper would otherwise describe whichever
    # channel comes first and offer the neighbouring socket's sensors.
    group = grouper.preview_for_category(
        primary_entry.device_id,
        primary_category,
        primary_entity_id=entity_id,
    )
    if group is None:
        connection.send_result(msg["id"], {"candidates": [], "allowed_roles": [], "category": primary_category})
        return

    existing_links: dict[str, str] = {}
    if bridge is not None:
        existing_links = bridge.entity_links.get(entity_id, {})

    candidates: list[dict[str, Any]] = []
    allowed_roles: set[str] = set()
    for link in [*group.linked_native, *group.linked_compatible]:
        if link.link_role:
            allowed_roles.add(link.link_role)
        # A role the user has already decided on by hand is never
        # suggested again, whatever the grouper thinks.
        role_taken = bool(link.link_role) and link.link_role in existing_links
        candidates.append(
            {
                "entity_id": link.entity_id,
                "domain": link.domain,
                "device_class": link.device_class,
                "friendly_name": link.friendly_name,
                "suggested_role": link.link_role or "",
                "compatible": True,
                "same_device": not link.is_cross_device,
                "currently_linked": link.entity_id in existing_links.values(),
                "linked_role": next(
                    (role for role, eid in existing_links.items() if eid == link.entity_id),
                    "",
                ),
                "preselected": link.preselected and not role_taken,
            }
        )
    candidates.sort(key=lambda c: (not c["same_device"], c["friendly_name"]))

    connection.send_result(
        msg["id"],
        {
            "candidates": candidates,
            "allowed_roles": sorted(allowed_roles),
            "accepted_roles": list(group.accepted_roles),
            "category": primary_category,
        },
    )
