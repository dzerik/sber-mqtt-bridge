"""Shared HA registry fields on a physical device or one of its child devices."""

from __future__ import annotations

from typing import Protocol, cast

from homeassistant.helpers import device_registry as dr


class DeviceRef(Protocol):
    """Identity and placement belong to the child, even when hardware is shared."""

    @property
    def id(self) -> str: ...

    @property
    def name(self) -> str | None: ...

    @property
    def name_by_user(self) -> str | None: ...

    @property
    def area_id(self) -> str | None: ...

    @property
    def identifiers(self) -> set[tuple[str, str]]: ...


def device_hardware(registry: dr.DeviceRegistry, device: DeviceRef) -> dr.DeviceEntry | None:
    """Resolve the entry that owns the physical device fields.

    Args:
        registry: Current HA registry.
        device: Registry entry of the entity, including child devices on newer HA.

    Returns:
        The main device, or None if the child's parent has already disappeared.
    """
    parent_id = getattr(device, "parent_device_id", None)
    if not isinstance(parent_id, str):
        # Older HA has no ChildDeviceEntry type. Only children have a parent ID.
        return cast(dr.DeviceEntry, device)
    parent = registry.async_get(parent_id)
    return parent if isinstance(parent, dr.DeviceEntry) else None
