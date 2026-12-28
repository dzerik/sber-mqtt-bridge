"""HA covers exported as Sber curtains, blinds or ordinary gates."""

from __future__ import annotations

from .opening import OpeningEntity

CURTAIN_ENTITY_CATEGORY = "curtain"


class CurtainEntity(OpeningEntity):
    """HA cover adapter retaining the legacy position accessors."""

    min_position = 0
    max_position = 100
    battery_level = 0

    def __init__(self, entity_data: dict, category: str = CURTAIN_ENTITY_CATEGORY) -> None:
        """Select the concrete category supplied by the cover factory."""
        super().__init__(category, entity_data)

    @property
    def current_position(self) -> int:
        """Return the normalized opening percentage for legacy consumers."""
        return int(self._profile.read().get("open_percentage", 0))
