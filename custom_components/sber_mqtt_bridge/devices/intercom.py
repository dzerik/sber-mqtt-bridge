"""Sber Intercom entity -- minimal implementation for intercom devices.

Available only via type override (sber_category: intercom).
Supports unlock and an optional incoming-call attribute or linked binary sensor.
"""

from __future__ import annotations

import logging
from collections.abc import Callable

from salute_c2c_spec.sber_models import make_bool_value, make_state

from ..sber_constants import SberFeature
from .base_entity import ROLE_INCOMING_CALL, CommandResult
from .on_off_entity import OnOffEntity

_LOGGER = logging.getLogger(__name__)

INTERCOM_CATEGORY = "intercom"
"""Sber device category for intercom entities."""


class IntercomEntity(OnOffEntity):
    """Sber intercom entity for door intercom devices.

    Maps to the Sber 'intercom' category. Available only via type override
    since there is no standard HA intercom domain.

    Only advertise the capabilities that HA can provide. The legacy reject_call
    handler is kept for cached models, but HA has no generic rejection service.

    ``on_off`` is **not** advertised even though the class reuses
    :class:`~.on_off_entity.OnOffEntity`: the "Доступные функции
    устройства" table on ``c2c/intercom`` lists only ``online``,
    ``incoming_call``, ``reject_call`` and ``unlock``.  A model carrying
    a function its category does not have can be rejected by the cloud as
    a whole, so up to 1.50 an intercom risked never showing up in the
    Sber app at all.  The on/off *command* handler stays: it costs
    nothing and keeps a hand-crafted redefinition working.
    """

    _supports_on_off = False
    LINKABLE_ROLES = (ROLE_INCOMING_CALL,)
    """``intercom`` has no ``on_off`` in the Sber spec — see the class docstring."""

    def __init__(self, entity_data: dict) -> None:
        """Initialize intercom entity.

        Args:
            entity_data: HA entity registry dict containing entity metadata.
        """
        super().__init__(INTERCOM_CATEGORY, entity_data)
        self._incoming_call: bool = False
        self._has_call_attribute = False

    def fill_by_ha_state(self, ha_state: dict) -> None:
        """Parse HA state and update intercom attributes.

        Args:
            ha_state: HA state dict with 'state' and 'attributes' keys.
        """
        super().fill_by_ha_state(ha_state)
        attrs = ha_state.get("attributes", {})
        if "incoming_call" not in self._linked_entities:
            self._has_call_attribute |= "incoming_call" in attrs
            self._incoming_call = attrs.get("incoming_call") in (True, "on", "true")

    def update_linked_data(self, role: str, ha_state: dict) -> None:
        """Read the selected binary sensor without generating a door command.

        Args:
            role: Link role assigned to the companion.
            ha_state: Current state of the linked entity.
        """
        if role == "incoming_call":
            self._incoming_call = ha_state.get("state") == "on"
        else:
            super().update_linked_data(role, ha_state)

    def _create_features_list(self) -> list[str]:
        """Return Sber feature list for intercom capabilities.

        Returns:
            List of Sber feature strings supported by this entity.
        """
        features = super()._create_features_list()
        if self._has_call_attribute or "incoming_call" in self._linked_entities:
            features.append("incoming_call")
        features.append("unlock")
        return features

    def _build_current_state(self) -> dict[str, dict]:
        """Build Sber current state payload with intercom attributes.

        Per the Sber spec, ``reject_call`` and ``unlock`` are command-only
        ENUM functions («не хранит состояние устройства») — they must NOT
        be published as states.  Publishing them as BOOL (pre-1.41.0
        behaviour) contradicted their declared ENUM type (issue #44 audit).

        Returns:
            Dict mapping entity_id to its Sber state representation.
        """
        base = super()._build_current_state()
        states = base[self.entity_id]["states"]
        if self._has_call_attribute or "incoming_call" in self._linked_entities:
            states.append(make_state(SberFeature.INCOMING_CALL, make_bool_value(self._incoming_call)))
        return base

    @property
    def _cmd_handlers(self) -> dict[str, Callable[[dict], list[CommandResult]]]:
        """Return dispatch map from Sber feature key to handler method."""
        return {
            SberFeature.ON_OFF: self._cmd_on_off,
            SberFeature.UNLOCK: self._cmd_unlock,
            SberFeature.REJECT_CALL: self._cmd_reject_call,
        }

    def _cmd_unlock(self, value: dict) -> list[CommandResult]:
        """Handle the ``unlock`` ENUM command — open the intercom lock.

        Per Sber docs the command carries ``enum_value: "unlock"``.  For a
        HA lock this maps to ``lock.unlock``, for a button to ``button.press``,
        and for a switch to ``switch.turn_on``.

        The literal ``"lock"`` domain below is *not* a hard-coded-domain
        defect: it is reached only inside the ``domain == "lock"`` branch,
        so it is equal to :meth:`get_entity_domain` by construction and
        keeps the ``lock.unlock`` service name next to its own domain.

        Args:
            value: Sber value dict from the command payload.

        Returns:
            List with a single HA service call.
        """
        if value.get("type") != "ENUM" or value.get("enum_value") != "unlock":
            return []
        domain = self.get_entity_domain()
        if domain == "lock":
            return [self._build_service_call("lock", "unlock", self.entity_id)]
        if domain == "button":
            return [self._build_service_call(domain, "press", self.entity_id)]
        return [self._build_on_off_service_call(self.entity_id, domain, True)]

    def _cmd_reject_call(self, value: dict) -> list[CommandResult]:
        """Handle the ``reject_call`` ENUM command.

        HA has no universal "reject intercom call" service — acknowledge
        the command with a state republish so Sber does not treat it as
        lost.

        Args:
            value: Sber value dict from the command payload.

        Returns:
            List with an update-state marker.
        """
        if value.get("type") != "ENUM":
            return []
        _LOGGER.debug("reject_call for %s: no HA service mapping, acknowledging", self.entity_id)
        return [{"update_state": True}]

    def _cmd_on_off(self, value: dict) -> list[CommandResult]:
        """Handle ``on_off`` for intercom (turn_on / turn_off).

        Args:
            value: Sber value dict from the command payload.

        Returns:
            List with a single HA service call, or empty list if type is wrong.
        """
        if value.get("type") != "BOOL":
            return []
        on = value.get("bool_value", False)
        domain = self.get_entity_domain()
        return [self._build_on_off_service_call(self.entity_id, domain, on)]
