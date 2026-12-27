"""Entity loader / registry for Sber MQTT Bridge.

Extracted from ``SberBridge`` to isolate HA entity registry lookups,
YAML overrides, link resolution, and conflict detection from the
bridge's transport and lifecycle concerns (SRP).

Usage::

    loader = SberEntityLoader(hass, entry)
    result = loader.load()
    # result.entities: dict[entity_id, BaseEntity]
    # result.enabled_entity_ids: list[str]
    # result.entity_links: dict[primary, dict[role, linked_id]]
    # result.linked_reverse: dict[linked_id, (primary, role)]
    # result.redefinitions: dict[entity_id, dict]
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er

from .const import (
    CONF_ENTITY_LINKS,
    CONF_ENTITY_OPTIONS,
    CONF_ENTITY_TYPE_OVERRIDES,
    CONF_EXPOSED_ENTITIES,
    CONF_PAUSED_ENTITIES,
)
from .custom_capabilities import get_custom_config
from .device_info import device_hardware
from .devices.base_entity import BaseEntity, DeviceData
from .entity_selection import switch_source
from .publication import active_entity_ids
from .sber_entity_map import climate_device_class, create_sber_entity

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant

    from .custom_capabilities import CustomConfig, EntityCustomConfig


def _extract_mac(connections: set[tuple[str, str]] | None) -> str:
    """Pick a normalised MAC address from ``DeviceEntry.connections``.

    Returns the first ``CONNECTION_NETWORK_MAC`` entry (already normalised
    by HA) or empty string when none present.
    """
    if not connections:
        return ""
    for kind, value in connections:
        if kind == dr.CONNECTION_NETWORK_MAC and value:
            return value
    return ""


_LOGGER = logging.getLogger(__name__)


@dataclass
class EntityLoadResult:
    """Result of a full entity reload pass.

    Attributes:
        entities: Fresh dict of ``entity_id → BaseEntity``.
        enabled_entity_ids: Ordered list of exposed entity IDs.
        entity_links: Mapping primary entity → {role: linked_entity_id}.
        linked_reverse: Reverse mapping linked_entity_id → (primary, role).
        redefinitions: Updated redefinitions dict (pruned of stale entries).
    """

    entities: dict[str, BaseEntity] = field(default_factory=dict)
    enabled_entity_ids: list[str] = field(default_factory=list)
    entity_links: dict[str, dict[str, str]] = field(default_factory=dict)
    linked_reverse: dict[str, tuple[str, str]] = field(default_factory=dict)
    redefinitions: dict[str, dict] = field(default_factory=dict)


class SberEntityLoader:
    """Build Sber ``BaseEntity`` instances from HA registry and YAML config.

    This class owns the read-only lookup logic that turns HA entity
    registry entries into Sber-friendly entity objects.  It does NOT own
    runtime state (debouncing, MQTT, acknowledgments) — those stay in
    ``SberBridge``.
    """

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        """Initialize the loader.

        Args:
            hass: Home Assistant core instance.
            entry: Config entry providing options (exposed IDs, overrides).
        """
        self._hass = hass
        self._entry = entry

    def load(
        self,
        existing_redefinitions: dict[str, dict] | None = None,
        unsaved_redefinitions: dict[str, dict] | None = None,
    ) -> EntityLoadResult:
        """Perform a full entity reload pass.

        Uses a swap-on-replace pattern: callers receive a new result set
        and should atomically replace their previous state to avoid race
        conditions with concurrent readers.

        Error-handling policy is deliberately asymmetric between the two
        phases — do NOT "align" them:

        * :meth:`_create_entities` — a broken entity is *dropped*.  A
          half-initialised entity would either publish garbage or make
          ``BaseEntity.to_sber_state`` raise later and abort the whole
          config publish.
        * :meth:`_apply_entity_links` — a broken *initial* linked state
          keeps the link.  The link itself is user configuration; the
          forwarder re-applies it on the next state change, so dropping
          it would silently lose settings for a transient read failure.

        Redefinitions are pruned against the *exposed* list (config
        options), not against successfully loaded entities: an entity that
        failed to load this pass (e.g. an unavailable light publishing a
        degenerate CCT range) must keep its user-assigned room/name for
        when it recovers.

        Args:
            existing_redefinitions: Current in-memory redefinitions; merged
                with persisted options before pruning stale entries.
            unsaved_redefinitions: Edits not persisted yet
                (:meth:`RedefinitionsStore.unsaved_edits`); they win over
                the persisted options, which still hold the older value.

        Returns:
            :class:`EntityLoadResult` ready for atomic swap.
        """
        result = EntityLoadResult()
        selected = set(self._entry.options.get(CONF_EXPOSED_ENTITIES, []))
        custom_config = get_custom_config(self._hass)

        # Merge persisted + in-memory redefinitions (persisted wins when conflict
        # because it reflects user's most recent explicit edit).
        merged_redefs: dict[str, dict] = dict(existing_redefinitions or {})
        saved_redefs: dict[str, dict] = self._entry.options.get("redefinitions", {})
        if saved_redefs:
            merged_redefs.update(saved_redefs)
            _LOGGER.debug("Loaded %d persisted redefinitions from options", len(saved_redefs))
        if unsaved_redefinitions:
            # A rename made seconds ago is newer than the persisted record the
            # store's debounce has not overwritten yet.
            merged_redefs.update(unsaved_redefinitions)

        result.entities = self._create_entities(active_entity_ids(self._entry.options), custom_config)
        result.entity_links, result.linked_reverse = self._apply_entity_links(result.entities)
        self._check_device_conflicts(result.entities)
        result.enabled_entity_ids = list(result.entities.keys())
        result.redefinitions = self._apply_room_overrides(merged_redefs, result.enabled_entity_ids, custom_config)
        # Prune stale redefinitions: keep only entries for still-enabled entities
        result.redefinitions = {k: v for k, v in result.redefinitions.items() if k in selected}
        _LOGGER.info(
            "Loaded %d Sber entities from %d exposed: %s",
            len(result.entities),
            len(result.enabled_entity_ids),
            ", ".join(result.enabled_entity_ids) if result.enabled_entity_ids else "(none)",
        )
        return result

    def _create_entities(
        self,
        enabled_ids: list[str],
        custom_config: CustomConfig,
    ) -> dict[str, BaseEntity]:
        """Create Sber entity objects from HA registry and fill initial state.

        Args:
            enabled_ids: Ordered list of entity IDs to expose.
            custom_config: Parsed YAML custom config.

        Returns:
            Dict mapping entity_id to the created BaseEntity subclass.
        """
        type_overrides: dict[str, str] = self._entry.options.get(CONF_ENTITY_TYPE_OVERRIDES, {})
        # Same reasoning as in :meth:`_apply_entity_options`: the whole
        # block is user-editable storage, so a non-mapping here must cost
        # the saved options, not the config entry.
        raw_entity_options = self._entry.options.get(CONF_ENTITY_OPTIONS, {})
        entity_options: dict[str, dict] = raw_entity_options if isinstance(raw_entity_options, dict) else {}
        if entity_options is not raw_entity_options:
            _LOGGER.warning(
                "Ignoring malformed %s block: expected a mapping, got %s",
                CONF_ENTITY_OPTIONS,
                type(raw_entity_options).__name__,
            )
        new_entities: dict[str, BaseEntity] = {}
        entity_reg = er.async_get(self._hass)
        device_reg = dr.async_get(self._hass)
        area_reg = ar.async_get(self._hass)

        for entity_id in enabled_ids:
            entry = entity_reg.async_get(entity_id)
            if entry is None:
                _LOGGER.warning("Entity %s not found in registry", entity_id)
                continue

            entity_area = area_reg.async_get_area(entry.area_id) if entry.area_id else None
            entity_data: dict[str, object] = {
                "entity_id": entry.entity_id,
                "area_id": entity_area.name if entity_area else "",
                "device_id": entry.device_id,
                "name": entry.name or entry.original_name or entry.entity_id,
                "original_name": entry.original_name,
                "platform": entry.platform,
                "unique_id": entry.unique_id,
                "original_device_class": entry.original_device_class or "",
                "entity_category": entry.entity_category,
                "icon": entry.icon,
                "disabled_by": entry.disabled_by,
                "hidden_by": entry.hidden_by,
            }

            yaml_cfg = custom_config.get(entity_id)
            sber_category = type_overrides.get(entity_id)
            if sber_category is None and yaml_cfg is not None and yaml_cfg.sber_type is not None:
                sber_category = yaml_cfg.sber_type
                _LOGGER.debug("YAML sber_type override for %s: %s", entity_id, sber_category)

            if entry.domain == "climate":
                entity_data["capabilities"] = entry.capabilities
                if not sber_category:
                    entity_data["original_device_class"] = climate_device_class(self._hass, entry)
            sber_entity = create_sber_entity(entity_id, entity_data, sber_category=sber_category)
            if sber_entity is None:
                continue

            new_entities[entity_id] = sber_entity
            self._apply_yaml_overrides(sber_entity, entity_id, yaml_cfg)
            self._apply_entity_options(sber_entity, entity_options.get(entity_id))
            self._link_device_registry(sber_entity, entry, device_reg, area_reg)

            state = self._hass.states.get(entity_id)
            if state is not None:
                ha_state_dict = {
                    "entity_id": state.entity_id,
                    "state": state.state,
                    "attributes": dict(state.attributes),
                }
                try:
                    sber_entity.fill_by_ha_state(ha_state_dict)
                except (TypeError, ValueError, KeyError, AttributeError):
                    # Per-entity isolation: one broken entity (e.g. a light
                    # with a degenerate CCT range raising ValueError in
                    # linear_converter) must not abort loading of all the
                    # others and take down async_setup_entry with it.
                    # The tuple is intentionally narrow: BaseException
                    # (asyncio.CancelledError, KeyboardInterrupt) must
                    # propagate instead of being swallowed here.
                    # WARNING (not exception): a degenerate CCT range is a
                    # user-level misconfiguration, not a bridge error — but
                    # this line is the only trace of an entity vanishing
                    # from the Sber payload, so it keeps the traceback.
                    _LOGGER.warning(
                        "Failed to fill initial state for %s — entity skipped",
                        entity_id,
                        exc_info=True,
                    )
                    new_entities.pop(entity_id, None)

        return new_entities

    @staticmethod
    def _apply_yaml_overrides(sber_entity: BaseEntity, entity_id: str, yaml_cfg: EntityCustomConfig | None) -> None:
        """Apply YAML config overrides (name, nicknames, groups, features)."""
        if yaml_cfg is None:
            return
        if yaml_cfg.sber_name is not None:
            sber_entity.name = yaml_cfg.sber_name
            _LOGGER.debug("YAML sber_name override for %s: %s", entity_id, yaml_cfg.sber_name)
        if yaml_cfg.sber_nicknames is not None:
            sber_entity.nicknames = yaml_cfg.sber_nicknames
        if yaml_cfg.sber_groups is not None:
            sber_entity.groups = yaml_cfg.sber_groups
        if yaml_cfg.sber_parent_id is not None:
            sber_entity.parent_entity_id = yaml_cfg.sber_parent_id
        if yaml_cfg.sber_partner_meta is not None:
            sber_entity.partner_meta = yaml_cfg.sber_partner_meta
        if yaml_cfg.sber_features_add is not None:
            sber_entity.extra_features = yaml_cfg.sber_features_add
            _LOGGER.debug("YAML sber_features_add for %s: %s", entity_id, yaml_cfg.sber_features_add)
        if yaml_cfg.sber_features_remove is not None:
            sber_entity.removed_features = yaml_cfg.sber_features_remove
            _LOGGER.debug("YAML sber_features_remove for %s: %s", entity_id, yaml_cfg.sber_features_remove)

    @staticmethod
    def _apply_entity_options(sber_entity: BaseEntity, options: dict | None) -> None:
        """Apply per-entity device options (``CONF_ENTITY_OPTIONS``).

        Applied in the same pass as the YAML overrides so the options are
        already in place before the initial ``fill_by_ha_state`` /
        ``update_linked_data`` — a gate's contact polarity must be known
        before the first contact reading is interpreted.

        Category-agnostic on purpose: what the keys mean is the device
        class's business (``BaseEntity.apply_entity_options``), and a
        class that declares no options ignores the call.

        The value is type-checked here rather than trusted: it comes from
        ``.storage/core.config_entries``, which a user can hand-edit and a
        downgrade can leave in an older shape.  Device classes are lenient
        about *keys* but all of them index the mapping, so a string or a
        number would raise out of the loader's per-entity loop — which has
        no ``try`` around this call — and abort the whole config entry
        setup, taking every other device out of Sber with it.  Now that
        every option-bearing category funnels through this one call, that
        is one guard for all of them.

        Args:
            sber_entity: Freshly created Sber entity.
            options: Option dict for this entity, or ``None`` when the
                user configured none.
        """
        if not options:
            return
        if not isinstance(options, dict):
            _LOGGER.warning(
                "Ignoring malformed per-entity options for %s: expected a mapping, got %s",
                sber_entity.entity_id,
                type(options).__name__,
            )
            return
        sber_entity.apply_entity_options(options)

    @staticmethod
    def _link_device_registry(
        sber_entity: BaseEntity,
        entry: er.RegistryEntry,
        device_reg: dr.DeviceRegistry,
        area_reg: ar.AreaRegistry | None = None,
    ) -> None:
        """Link device registry data to entity if it belongs to a device.

        When the device cannot be attached — it disappeared from the
        device registry between the two reads, or its id does not match
        the one cached on the entity registry entry — the entity is
        *demoted to standalone* by clearing ``device_id``.

        This is load-bearing, not cosmetic: ``BaseEntity.to_sber_state``
        raises ``RuntimeError`` for ``device_id set + linked_device None``,
        and ``build_devices_list_json`` does not catch ``RuntimeError``,
        so leaving that contradictory state would abort the publication of
        the *entire* device list — every device, not just the broken one.
        """
        if entry.device_id is None:
            return
        device = device_reg.async_get(entry.device_id)
        if device is None:
            _LOGGER.warning(
                "Device %s of %s is missing from the device registry — exposing the entity to Sber as standalone",
                entry.device_id,
                sber_entity.entity_id,
            )
            sber_entity.device_id = None
            return
        device_area = area_reg.async_get_area(device.area_id) if area_reg and device.area_id else None
        hardware = device_hardware(device_reg, device)
        device_data: DeviceData = {
            "id": device.id,
            # ``or ""`` keeps the TypedDict contract (``name: str``) for a
            # device the registry knows under no name at all; every reader
            # falls back through ``or`` anyway, so "" and None behave alike.
            "name": device.name_by_user or device.name or "",
            "area_id": device_area.name if device_area else (device.area_id or ""),
            "manufacturer": (hardware.manufacturer if hardware else None) or "Unknown",
            "model": (hardware.model if hardware else None) or "Unknown",
            "model_id": (hardware.model_id if hardware else None) or "",
            "hw_version": (hardware.hw_version if hardware else None) or "1",
            "sw_version": (hardware.sw_version if hardware else None) or "1",
            "serial_number": (hardware.serial_number if hardware else None) or "",
            "mac": _extract_mac(hardware.connections if hardware else None),
        }
        try:
            sber_entity.link_device(device_data)
        except ValueError:
            _LOGGER.warning(
                "Device ID mismatch for %s (entity → %s, registry → %s) — exposing the entity to Sber as standalone",
                sber_entity.entity_id,
                sber_entity.device_id,
                device.id,
            )
            sber_entity.device_id = None

    def _apply_entity_links(
        self, new_entities: dict[str, BaseEntity]
    ) -> tuple[dict[str, dict[str, str]], dict[str, tuple[str, str]]]:
        """Resolve and apply entity links (linked sensors) from config options."""
        raw_links: dict[str, dict[str, str]] = self._entry.options.get(CONF_ENTITY_LINKS, {})
        new_links: dict[str, dict[str, str]] = {}
        new_reverse: dict[str, tuple[str, str]] = {}
        paused = set(self._entry.options.get(CONF_PAUSED_ENTITIES, ()))
        for primary_id, roles in raw_links.items():
            if primary_id not in new_entities:
                continue
            primary_entity = new_entities[primary_id]
            valid_roles: dict[str, str] = {}
            for role, linked_id in roles.items():
                # A legacy import can also mention an explicitly paused
                # primary as a companion. Keep the saved link inactive.
                if linked_id in paused:
                    continue
                # Guard: prevent linking an entity that is itself a primary —
                # would cause duplicate publication to Sber cloud.
                if linked_id in new_entities:
                    _LOGGER.warning(
                        "Entity %s is both a primary and a linked sensor for %s "
                        "(role=%s) — link ignored to prevent duplicate publication",
                        linked_id,
                        primary_id,
                        role,
                    )
                    continue
                valid_roles[role] = linked_id
                new_reverse[linked_id] = (primary_id, role)
                # Register the link BEFORE reading the initial state: the
                # link exists because the user configured it, not because
                # the companion already has a state object.  At HA start
                # the linked integration often loads after this one, and a
                # composite device (ImpulseGateEntity) that believes it has
                # no link publishes a fabricated position with online=true
                # and drops its safety guard.
                primary_entity.register_link(role, linked_id)
                linked_state = self._hass.states.get(linked_id)
                if linked_state is None:
                    log_fn = _LOGGER.debug if not self._hass.is_running else _LOGGER.warning
                    log_fn(
                        "Linked entity %s (role=%s) for %s — state not yet available",
                        linked_id,
                        role,
                        primary_id,
                    )
                    continue
                ha_state_dict = {
                    "entity_id": linked_state.entity_id,
                    "state": linked_state.state,
                    "attributes": dict(linked_state.attributes),
                }
                try:
                    primary_entity.update_linked_data(role, ha_state_dict)
                except (TypeError, ValueError, KeyError, AttributeError):
                    # Keep the link registered even when the initial linked
                    # state cannot be applied — the forwarder retries on the
                    # next state change; dropping the link would silently
                    # lose the user's configuration.  Narrow tuple on
                    # purpose: BaseException must propagate (see load()).
                    _LOGGER.exception(
                        "Failed to apply initial linked state %s (role=%s) for %s",
                        linked_id,
                        role,
                        primary_id,
                    )
            if valid_roles:
                new_links[primary_id] = valid_roles
                _LOGGER.info("Entity links for %s: %s", primary_id, valid_roles)
        return new_links, new_reverse

    def _check_device_conflicts(self, entities: dict[str, BaseEntity]) -> None:
        """Warn only when multiple exports have the same proven source switch."""
        registry = er.async_get(self._hass)
        outputs: dict[str, str] = {}
        for eid in entities:
            entry = registry.async_get(eid)
            if entry is None:
                continue
            source = switch_source(self._hass, registry, entry) or eid
            first = outputs.setdefault(source, eid)
            if first != eid:
                _LOGGER.warning("Exports %s and %s control %s and may cause duplicates", first, eid, source)

    @staticmethod
    def _apply_room_overrides(
        redefinitions: dict[str, dict],
        enabled_ids: list[str],
        custom_config: CustomConfig,
    ) -> dict[str, dict]:
        """Merge YAML room overrides into redefinitions."""
        redefinitions = dict(redefinitions)
        for entity_id in enabled_ids:
            yaml_cfg = custom_config.get(entity_id)
            if yaml_cfg is None or yaml_cfg.sber_room is None:
                continue
            if entity_id not in redefinitions:
                redefinitions[entity_id] = {"room": yaml_cfg.sber_room}
            elif "room" not in redefinitions[entity_id]:
                redefinitions[entity_id]["room"] = yaml_cfg.sber_room
            _LOGGER.debug("YAML sber_room override for %s: %s", entity_id, yaml_cfg.sber_room)
        return redefinitions
