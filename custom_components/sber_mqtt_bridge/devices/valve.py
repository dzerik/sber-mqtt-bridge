"""HA valves exported as Sber opening devices."""

from __future__ import annotations

from .opening import OpeningEntity

VALVE_CATEGORY = "valve"


class ValveEntity(OpeningEntity):
    """Expose position commands only on HA valves supporting SET_POSITION."""

    def __init__(self, entity_data: dict) -> None:
        """Initialize a valve with the shared opening profile."""
        super().__init__(VALVE_CATEGORY, entity_data)

    @property
    def is_open(self) -> bool:
        """Preserve the binary state accessor used by existing integrations."""
        return self.state == "open"
