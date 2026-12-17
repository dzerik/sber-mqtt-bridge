"""Shared HA registry rules for the wizard, domain and label selection."""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from homeassistant.const import CONF_ENTITY_ID
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er

from .const import CONF_ENTITY_LINKS, CONF_EXPOSED_ENTITIES, DOMAIN
from .sber_entity_map import SUPPORTED_DOMAINS, categories_for_domain

DOMAIN_PRIORITY: dict[str, int] = {
    "light": 100,
    "cover": 95,
    "climate": 90,
    "water_heater": 85,
    "humidifier": 80,
    "vacuum": 78,
    "media_player": 76,
    "fan": 74,
    "valve": 72,
    "lock": 70,
    "switch": 40,
    "script": 32,
    "button": 30,
    "input_boolean": 30,
    "input_button": 30,
    "scene": 30,
    "event": 30,
    "binary_sensor": 20,
    "sensor": 18,
}
"""Presentation order. Rank never decides how many channels a device has."""

_TELEMETRY = {"sensor", "binary_sensor"}


@dataclass(slots=True)
class BulkSelection:
    """Additions only. The caller retains all previously exposed entities."""

    additions: dict[str, er.RegistryEntry] = field(default_factory=dict)
    skipped: Counter[str] = field(default_factory=Counter)


def _automatic_type(entry: er.RegistryEntry) -> bool:
    """Can the loader construct a device without a manual category override?"""
    return bool(categories_for_domain(entry.domain, entry.original_device_class))


def available_for_export(entry: er.RegistryEntry, devices: dr.DeviceRegistry) -> bool:
    """Check hard exclusions for both discovery and last-minute wizard validation."""
    if entry.platform == DOMAIN or entry.disabled_by is not None:
        return False
    # Mapping access triggers HA's deprecation checks on every entity lookup.
    device = devices.async_get(entry.device_id) if entry.device_id else None
    return device is None or device.disabled_by is None


def switch_source(hass: HomeAssistant, registry: er.EntityRegistry, entry: er.RegistryEntry) -> str | None:
    """Resolve switch_as_x via the HA config entry. Never infer aliases from names.

    Args:
        hass: Home Assistant instance.
        registry: Registry for resolving HA's stored entity UUIDs.
        entry: Candidate wrapper or independent entity.
    """
    if entry.platform != "switch_as_x" or not entry.config_entry_id:
        return None
    config = hass.config_entries.async_get_entry(entry.config_entry_id)
    ref = config.options.get(CONF_ENTITY_ID) if config else None
    if not isinstance(ref, str):
        return None
    source = er.async_resolve_entity_id(registry, ref)
    return source if source and source.startswith("switch.") else None


def linked_entity_ids(options: Mapping[str, Any]) -> set[str]:
    """Collect companion IDs reserved by the current export, even while HA is starting.

    Args:
        options: Current bridge options, including the primary IDs and saved role mappings.

    Returns:
        Linked channels only. Orphan mappings do not reserve channels and an existing
        standalone export still takes precedence, just as in the entity loader.
    """
    exposed = set(options.get(CONF_EXPOSED_ENTITIES, []))
    links = options.get(CONF_ENTITY_LINKS, {})
    return {linked for owner in exposed for linked in links.get(owner, {}).values()} - exposed


class SelectionCatalog:
    """One read-only view of the HA registries for a single discovery request."""

    def __init__(
        self,
        hass: HomeAssistant,
        exposed: set[str],
        registry: er.EntityRegistry | None = None,
        devices: dr.DeviceRegistry | None = None,
        *,
        linked_ids: set[str] | None = None,
    ) -> None:
        self.exposed = exposed
        self.linked_ids = linked_ids or set()
        registry = registry or er.async_get(hass)
        devices = devices or dr.async_get(hass)
        # Keep possible linked sensors even when they cannot stand alone.
        self.entries: list[er.RegistryEntry] = []
        self.excluded_ids: list[str] = []
        for entry in registry.entities.values():
            if entry.entity_id in self.linked_ids or not available_for_export(entry, devices):
                if entry.entity_id not in exposed and entry.domain in SUPPORTED_DOMAINS:
                    self.excluded_ids.append(entry.entity_id)
                continue
            self.entries.append(entry)

        self._represented: set[str] = set()
        # Prefer an existing export, then a visible, supported switch_as_x view.
        wrappers = (e for e in self.entries if e.platform == "switch_as_x")
        for wrapper in sorted(
            wrappers, key=lambda e: (e.entity_id not in exposed, -DOMAIN_PRIORITY.get(e.domain, 0), e.entity_id)
        ):
            if wrapper.entity_id not in exposed and self._skip_reason(wrapper):
                continue
            source = switch_source(hass, registry, wrapper)
            if source:
                self._represented.add(wrapper.entity_id if source in exposed or source in self._represented else source)

    @classmethod
    def from_options(cls, hass: HomeAssistant, options: Mapping[str, Any]) -> SelectionCatalog:
        """Build a primary selector without counting linked readings as standalone exports."""
        return cls(hass, set(options.get(CONF_EXPOSED_ENTITIES, [])), linked_ids=linked_entity_ids(options))

    def manual_reason(self, entry: er.RegistryEntry) -> str | None:
        """Explain why a primary is only available by explicit choice."""
        if entry.entity_id in self._represented:
            return "represented"
        if entry.entity_category:
            return str(entry.entity_category)
        if entry.hidden_by:
            return "hidden"
        return None

    def _skip_reason(self, entry: er.RegistryEntry) -> str | None:
        """Automatic selection requires an exportable type as well as a visible control."""
        if reason := self.manual_reason(entry):
            return reason
        return None if _automatic_type(entry) else "unsupported"

    def selectable(self) -> list[er.RegistryEntry]:
        """Offer domains and labels of compatible new outputs only."""
        return [
            e
            for e in self.entries
            if e.entity_id not in self.exposed and e.domain in SUPPORTED_DOMAINS and not self._skip_reason(e)
        ]

    def bulk(self, domains: list[str], labels: list[str] | None = None) -> BulkSelection:
        """Recommend distinct outputs. Group telemetry only on a broad scan.

        Args:
            domains: HA domains requested by the user.
            labels: Optional labels applied directly to the entity in HA.
        """
        result = BulkSelection()
        selected = set(domains)
        candidates = []
        for entry in self.entries:
            if entry.domain not in selected or entry.entity_id in self.exposed:
                continue
            if labels is not None and not entry.labels.intersection(labels):
                continue
            if reason := self._skip_reason(entry):
                result.skipped[reason] += 1
            else:
                candidates.append(entry)

        # Only the full scan infers that a reading belongs to a control.
        # Selecting a sensor domain or label explicitly must still work.
        controlled: set[str] = set()
        if labels is None and selected == set(SUPPORTED_DOMAINS):
            controlled = {
                entry.device_id
                for entry in self.entries
                if entry.device_id and entry.domain not in _TELEMETRY and entry.entity_id in self.exposed
            }
            controlled.update(e.device_id for e in candidates if e.device_id and e.domain not in _TELEMETRY)
        for entry in sorted(candidates, key=lambda e: (-DOMAIN_PRIORITY[e.domain], e.entity_id)):
            if entry.device_id in controlled and entry.domain in _TELEMETRY:
                result.skipped["telemetry"] += 1
            else:
                result.additions[entry.entity_id] = entry
        return result
