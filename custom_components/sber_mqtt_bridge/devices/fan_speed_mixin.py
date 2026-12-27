"""FanSpeedMixin — shared Sber HVAC fan-speed logic.

Reused by :class:`HvacFanEntity` and :class:`HvacAirPurifierEntity`,
which both expose an HA fan platform via the Sber ``hvac_air_flow_power``
feature with the same set of speed enum values.
"""

from __future__ import annotations

import logging

from salute_mapper.modes import (
    SBER_SPEED_VALUES as SBER_SPEED_VALUES,
)
from salute_mapper.modes import (
    SPEED_TO_PERCENTAGE as _SBER_SPEED_TO_PERCENTAGE,
)
from salute_mapper.modes import (
    percentage_to_speed as _percentage_to_sber_speed,
)

from ..sber_constants import SberValueType
from .base_entity import BaseEntity, CommandResult

_LOGGER = logging.getLogger(__name__)


class FanSpeedMixin(BaseEntity):
    """Reusable Sber fan-speed helpers.

    Requires the host entity to expose:
    * ``self.preset_mode: str | None``
    * ``self.preset_modes: list[str]``
    * ``self.percentage: int | None``
    * ``self.entity_id: str``
    * ``self.get_entity_domain() -> str`` from BaseEntity
    * ``self._build_service_call(domain, service, entity_id, data)`` from BaseEntity
    * ``self._build_on_off_service_call(entity_id, domain, on)`` from BaseEntity

    The mixin does not define its own state — it only delegates between
    Sber speed enum values and HA fan platform calls.  The service domain
    comes from the host entity's own id (:meth:`BaseEntity.get_entity_domain`)
    instead of a hard-coded ``fan``, so an entity forced into ``hvac_fan`` /
    ``hvac_air_purifier`` by a user type override is driven through
    services that actually exist for it.  For a ``fan.*`` entity — the only
    domain these two categories map to — the emitted calls are unchanged.

    Also provides the two Sber command handlers shared by every HA
    ``fan``-backed category (``on_off`` / ``hvac_air_flow_power``).
    Hosts still declare their own ``_cmd_handlers`` map — the mixin only
    supplies the implementations so the two categories cannot drift.
    """

    preset_mode: str | None
    preset_modes: list[str]
    percentage: int | None

    def _get_sber_speed(self) -> str | None:
        """Get current fan speed as Sber ENUM value.

        Uses preset_mode if it matches Sber values, otherwise converts
        percentage to a speed ENUM.

        Returns:
            Sber speed string or None if not determinable.
        """
        if self.preset_mode and self.preset_mode in SBER_SPEED_VALUES:
            return self.preset_mode
        if self.percentage is not None:
            return _percentage_to_sber_speed(self.percentage)
        return None

    def _cmd_on_off(self, value: dict) -> list[CommandResult]:
        """Handle ``on_off``: turn_on / turn_off in the entity's own domain.

        Args:
            value: Sber value dict from the command payload.

        Returns:
            List of HA service call dicts to execute (empty when the
            payload is not a BOOL).
        """
        if value.get("type") != SberValueType.BOOL:
            return []
        on = value.get("bool_value", False)
        return [self._build_on_off_service_call(self.entity_id, self.get_entity_domain(), on)]

    def _cmd_air_flow_power(self, value: dict) -> list[CommandResult]:
        """Handle ``hvac_air_flow_power``: fan speed via preset_mode or percentage.

        Args:
            value: Sber value dict from the command payload.

        Returns:
            List of HA service call dicts to execute (empty when the
            payload is not an ENUM).
        """
        if value.get("type") != SberValueType.ENUM:
            return []
        return self._cmd_fan_speed(value.get("enum_value"))

    def _cmd_fan_speed(self, speed: str | None) -> list[CommandResult]:
        """Handle Sber fan speed ENUM → HA preset_mode or percentage."""
        if not speed:
            return []
        domain = self.get_entity_domain()
        if speed in self.preset_modes:
            return [self._build_service_call(domain, "set_preset_mode", self.entity_id, {"preset_mode": speed})]
        pct = _SBER_SPEED_TO_PERCENTAGE.get(speed)
        if pct is None:
            return []
        if pct == 0:
            # 'auto' mode -- turn on without specific speed
            return [self._build_service_call(domain, "turn_on", self.entity_id)]
        return [self._build_service_call(domain, "set_percentage", self.entity_id, {"percentage": pct})]
