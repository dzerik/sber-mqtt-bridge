"""Adapt the shared opening profile to MQTT devices, states and HA service calls."""

from __future__ import annotations

from collections.abc import Callable
from functools import partial
from typing import ClassVar

from salute_c2c_spec._generated.obligatory_features import CATEGORY_OBLIGATORY_FEATURES
from salute_c2c_spec.sber_models import make_state_for
from salute_mapper.openings import opening_profile, percentage

from .base_entity import SENSOR_LINK_ROLES, AttrSpec, BaseEntity, CommandResult
from .battery_signal_mixin import BATTERY_SIGNAL_ATTR_SPECS, BatteryAndSignalLinkMixin
from .profile import profile_parameters


class OpeningEntity(BatteryAndSignalLinkMixin, BaseEntity):
    """Common HA lifecycle for valves, curtains, ordinary gates and blinds."""

    LINKABLE_ROLES = SENSOR_LINK_ROLES
    ATTR_SPECS: ClassVar[tuple[AttrSpec, ...]] = (*BATTERY_SIGNAL_ATTR_SPECS,)

    def __init__(self, category: str, entity_data: dict) -> None:
        """Initialize the model before HA sends the first state."""
        super().__init__(category, entity_data)
        self._profile = opening_profile(category, None, {})
        self._last_open_state = "close"

    def fill_by_ha_state(self, ha_state: dict) -> None:
        """Refresh capabilities and remember the last settled state across outages."""
        super().fill_by_ha_state(ha_state)
        self._apply_attr_specs(self.attributes)
        if not self._is_online:
            # Offline HA snapshots can omit supported_features and other attributes.
            return
        self._profile = opening_profile(self.category, self.state, self.attributes)
        status = self._profile.read()["open_state"]
        if status in ("open", "close"):
            self._last_open_state = status

    def _create_features_list(self) -> list[str]:
        """Include only selected controls, readings and category-compatible sensors."""
        features = [*super()._create_features_list(), *self._profile.describe()]
        if self.category != "gate":
            self._append_battery_signal_features(features)
        elif self._signal_strength_raw is not None:
            features.append("signal_strength")
        return features

    def create_allowed_values_list(self) -> dict[str, dict]:
        """Serialize options and limits after applying device overrides."""
        return profile_parameters(self._profile, self.get_final_features_list())

    def _build_current_state(self) -> dict[str, dict]:
        """Keep mandatory offline readings without simulating movement or position."""
        states = [make_state_for("online", self._is_online)]
        if not self._is_online:
            if "open_state" in CATEGORY_OBLIGATORY_FEATURES.get(self.category, ()):
                states.append(make_state_for("open_state", self._last_open_state))
        else:
            states.extend(make_state_for(key, value) for key, value in self._profile.read(report=True).items())
            if self.category != "gate":
                self._append_battery_signal_states(states)
            elif self._signal_strength_raw is not None:
                self._append_signal_strength_state(states)
        return {self.entity_id: {"states": states}}

    @property
    def _cmd_handlers(self) -> dict[str, Callable[[dict], list[CommandResult]]]:
        """Bind legacy aliases only while the matching control is enabled."""
        features = set(self.get_final_features_list())
        handlers: dict[str, Callable[[dict], list[CommandResult]]] = {
            cap.key: partial(self._command, cap.key) for cap in self._profile.capabilities if cap.key in features
        }
        if self.category != "valve" and "open_percentage" in handlers:
            handlers["cover_position"] = handlers["open_percentage"]
        return handlers

    def _command(self, key: str, packet: dict) -> list[CommandResult]:
        """Decode a C2C command and wrap the mapper's plan for the bridge executor."""
        if key == "open_set":
            if packet.get("type", "ENUM") != "ENUM":
                return []
            value = packet.get("enum_value")
        else:
            if packet.get("type", "INTEGER") != "INTEGER":
                return []
            # Older cover clients send untyped, sometimes out-of-range integers.
            raw = packet.get("integer_value")
            if isinstance(raw, bool) or not isinstance(raw, (str, int)):
                return []
            try:
                value = int(raw)
            except ValueError:
                return []
            if self.category != "valve" and key == "open_percentage":
                value = percentage(value)
        call = self._profile.action(key, value)
        if call is None:
            return []
        return [self._build_service_call(self.get_entity_domain(), call.service, self.entity_id, call.data or None)]
