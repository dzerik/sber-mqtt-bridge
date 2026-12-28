"""Resolve HA companion readings by device, role and channel for all Bridge entry points."""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass

from homeassistant.const import EntityCategory
from homeassistant.helpers import entity_registry as er
from salute_mapper.links import choose_channel, shares_channel_prefix

from .devices.base_entity import ENERGY_LINK_ROLES, LinkableRole, resolve_link_role

CROSS_DEVICE_EXCLUDED_ROLES = frozenset(role.role for role in ENERGY_LINK_ROLES)
"""Electrical measurements belong to the same physical device as the output."""


def effective_device_class(entry: er.RegistryEntry) -> str:
    """Return the device class Home Assistant actually shows for ``entry``.

    HA keeps two values: ``original_device_class`` (what the integration
    reported) and ``device_class`` (the user's "Show as" override in the
    entity settings).  The override wins everywhere in HA, so it must win
    here too — otherwise a user who marks a cover as *Garage* to steer it
    into the Sber ``gate`` category is silently ignored (issues #50/#51).

    Args:
        entry: Entity registry entry.

    Returns:
        The effective device class, or ``""`` when neither is set.
    """
    return entry.device_class or entry.original_device_class or ""


def allows_external(role: str, *, has_native: bool) -> bool:
    """Offer external readings manually only for unfilled, non-electrical roles."""
    return not has_native and role not in CROSS_DEVICE_EXCLUDED_ROLES


def _different_number(primary: str, reading: str) -> bool:
    """Detect explicit sibling numbers even if the other outlet is absent from HA."""
    channel = primary.partition(".")[2]
    match = re.fullmatch(r"(.+?)([0-9]+)", channel)
    if not match:
        return False
    stem, number = match.groups()
    sensor = reading.partition(".")[2]
    suffix = sensor.removeprefix(stem).partition("_")[0]
    return sensor.startswith(stem) and suffix.isdecimal() and suffix != number


def _choose(primary: str, candidates: list[str], role: str, outputs: set[str]) -> tuple[str | None, str]:
    index, reason = choose_channel(primary, candidates)
    if index is None:
        return None, reason
    sensor = candidates[index]
    if role in CROSS_DEVICE_EXCLUDED_ROLES:
        # A single meter can still belong to a different output. A longer
        # channel ID also wins over a common prefix (pump vs pump_second).
        if shares_channel_prefix(primary, sensor):
            if any(len(other) > len(primary) and shares_channel_prefix(other, sensor) for other in outputs):
                return None, "ambiguous"
        elif outputs - {primary} or _different_number(primary, sensor):
            return None, "ambiguous"
    return sensor, reason


@dataclass(frozen=True, slots=True)
class LinkChoice:
    """One role's manual candidates, optional suggestion and panel explanation."""

    native: list[str]
    suggested: str | None
    reason: str
    external: bool


class LinkIndex:
    """Index one HA snapshot, keeping outlet identity separate from sensor availability."""

    def __init__(self) -> None:
        """Start with no outputs or readings."""
        self._outputs: dict[str, set[str]] = {}
        self._readings: dict[tuple[str, str], set[str]] = {}
        self._origins: dict[str, set[str]] = {}

    def add(self, entry: er.RegistryEntry, *, available: bool = True) -> str:
        """Remember the output even when it is already exported or outside a filter.

        Args:
            entry: HA registry entry from the current snapshot.
            available: Whether the reading can be offered for a new link.

        Returns:
            The available reading's role or an empty string.
        """
        device = entry.device_id
        if not device:
            return ""
        if entry.domain == "switch" and entry.entity_category != EntityCategory.CONFIG:
            self._outputs.setdefault(device, set()).add(entry.entity_id)
        if not available:
            return ""
        role = resolve_link_role(entry.domain, effective_device_class(entry))
        if role:
            self._readings.setdefault((device, role), set()).add(entry.entity_id)
            self._origins.setdefault(role, set()).add(device)
        return role

    def choice(self, primary: str, device: str | None, role: str) -> LinkChoice:
        """Resolve a role without auto-selecting a reading from another device.

        Args:
            primary: Exact primary entity ID.
            device: Parent device ID, if present.
            role: A role accepted by this category.

        Returns:
            Deterministic IDs, suggestion, reason and availability of external alternatives.
        """
        key = device or ""
        native = sorted(self._readings.get((key, role), set()) - {primary})
        suggested, reason = _choose(primary, native, role, self._outputs.get(key, set()))
        origins = self._origins.get(role, set())
        external = bool(
            device
            and allows_external(role, has_native=bool(native))
            and origins
            and (len(origins) > 1 or key not in origins)
        )
        return LinkChoice(native, suggested, reason, external)

    def select(self, primary: str, device: str | None, roles: Iterable[LinkableRole]) -> dict[str, str]:
        """Return at most one unambiguous reading per accepted role.

        Args:
            primary: Primary entity ID.
            device: Parent device ID.
            roles: Roles declared by the actual entity class.

        Returns:
            A role to entity ID mapping for automatic use.
        """
        return {
            spec.role: sensor
            for spec in roles
            if (sensor := self.choice(primary, device, spec.role).suggested) is not None
        }


def select_native_links(
    *, primary_entity_id: str, siblings: list[er.RegistryEntry], accepted_roles: tuple[LinkableRole, ...]
) -> dict[str, str]:
    """Resolve a single device's siblings for callers without a shared index."""
    index = LinkIndex()
    for entry in siblings:
        index.add(entry)
    parents = {entry.device_id for entry in siblings}
    if len(parents) != 1:
        return {}
    return index.select(primary_entity_id, parents.pop(), accepted_roles)


def pick_role_match(primary_entity_id: str, candidates: list[er.RegistryEntry]) -> er.RegistryEntry | None:
    """Return one compatible candidate for the original single-role interface."""
    if not candidates:
        return None
    role = resolve_link_role(candidates[0].domain, effective_device_class(candidates[0]))
    selected, _ = _choose(primary_entity_id, [entry.entity_id for entry in candidates], role, set())
    return next((entry for entry in candidates if entry.entity_id == selected), None)
