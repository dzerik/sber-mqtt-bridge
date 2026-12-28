"""Sber Climate (AC) entity -- maps HA climate entities to Sber hvac_ac category."""

from __future__ import annotations

import math
from collections.abc import Callable, Mapping
from functools import partial
from typing import ClassVar

from salute_c2c_spec.sber_models import make_state_for
from salute_mapper.c2c_climate import CLIMATE_COMMANDS, ClimateSnapshot, Setpoint
from salute_mapper.modes import (
    HA_TO_SBER_FAN_MODE as HA_TO_SBER_FAN_MODE,
)
from salute_mapper.modes import (
    HA_TO_SBER_SWING as HA_TO_SBER_SWING,
)
from salute_mapper.modes import (
    HA_TO_SBER_THERMOSTAT_MODE as HA_TO_SBER_THERMOSTAT_MODE,
)
from salute_mapper.modes import (
    HA_TO_SBER_WORK_MODE as HA_TO_SBER_WORK_MODE,
)
from salute_mapper.modes import (
    PRESET_TO_SBER_WORK_MODE as PRESET_TO_SBER_WORK_MODE,
)
from salute_mapper.modes import (
    SBER_TO_HA_SWING as SBER_TO_HA_SWING,
)
from salute_mapper.modes import (
    SBER_TO_HA_THERMOSTAT_MODE as SBER_TO_HA_THERMOSTAT_MODE,
)
from salute_mapper.modes import (
    SBER_TO_HA_WORK_MODE as SBER_TO_HA_WORK_MODE,
)
from salute_mapper.modes import (
    SBER_WORK_MODE_TO_PRESET as SBER_WORK_MODE_TO_PRESET,
)

from .base_entity import (
    ROLE_TEMPERATURE,
    AttrSpec,
    BaseEntity,
    CommandResult,
    _safe_clamped_int_parser,
    _safe_float_parser,
    _safe_int_parser,
)
from .profile import profile_parameters

CLIMATE_CATEGORY = "hvac_ac"
"""Sber device category for air conditioner / HVAC entities."""


def _finite_float_parser(value: object) -> float | None:
    """Parse a value to float, returning None for non-finite results (NaN, Inf)."""
    parsed = _safe_float_parser(value)
    if parsed is not None and math.isfinite(parsed):
        return parsed
    return None


def _command_temperature(packet: dict) -> float | None:
    """Preserve exact setpoints when Sber also sends the truncated integer (#101)."""
    has_float = "float_value" in packet
    has_int = "integer_value" in packet
    if isinstance(packet.get("float_value"), bool) or isinstance(packet.get("integer_value"), bool):
        return None
    if has_float != has_int:
        expected_kind = "FLOAT" if has_float else "INTEGER"
        if packet.get("type", expected_kind) != expected_kind:
            return None
        return _finite_float_parser(packet["float_value" if has_float else "integer_value"])

    kind = packet.get("type")
    if not has_float or kind not in ("INTEGER", "FLOAT"):
        return None
    precise = _finite_float_parser(packet["float_value"])
    whole = _finite_float_parser(packet["integer_value"])
    if precise is None or whole is None or not whole.is_integer():
        return None
    # Some clients include the inactive protobuf field at its zero default.
    if kind == "INTEGER" and precise == 0:
        return whole
    if kind == "FLOAT" and whole == 0:
        return precise
    return precise if math.trunc(precise) == whole else None


def _parse_target_step(value: object) -> float | None:
    """Ignore invalid increments, retaining the last usable capability."""
    if isinstance(value, bool):
        return None
    step = _safe_float_parser(value)
    return step if step is not None and step > 0 else None


def _safe_bool_or_none(value: object) -> bool | None:
    """Parse to bool preserving None (for child_lock detection)."""
    if value is None:
        return None
    return bool(value)


class ClimateEntity(BaseEntity):
    """HA adapter for a climate profile, including linked temperatures and saved ranges."""

    LINKABLE_ROLES = (ROLE_TEMPERATURE,)

    ATTR_SPECS: ClassVar[tuple[AttrSpec, ...]] = (
        AttrSpec(
            field="temperature",
            attr_keys=("current_temperature",),
            parser=_finite_float_parser,
        ),
        AttrSpec(
            field="target_temperature",
            attr_keys=("temperature",),
            parser=_finite_float_parser,
            # A climate entity that is off (and Tuya/Xiaomi/generic_thermostat
            # even while on) publishes ``temperature: None``.  Clearing the
            # known setpoint on such a state left the obligatory
            # ``hvac_temp_set`` out of the publish and Sber dropped the
            # device, so the last known value is kept instead.
            preserve_on_missing=True,
        ),
        AttrSpec(
            field="_target_temp_high",
            attr_keys=("target_temp_high",),
            parser=_finite_float_parser,
        ),
        AttrSpec(
            field="_target_temp_low",
            attr_keys=("target_temp_low",),
            parser=_finite_float_parser,
        ),
        AttrSpec(
            field="fan_modes",
            converter=lambda attrs: attrs.get("fan_modes") or [],
            default=[],
        ),
        AttrSpec(
            field="swing_modes",
            converter=lambda attrs: attrs.get("swing_modes") or [],
            default=[],
        ),
        AttrSpec(
            field="swing_horizontal_modes",
            converter=lambda attrs: attrs.get("swing_horizontal_modes") or [],
            default=[],
        ),
        AttrSpec(
            field="hvac_modes",
            converter=lambda attrs: attrs.get("hvac_modes") or [],
            default=[],
        ),
        AttrSpec(
            field="fan_mode",
            attr_keys=("fan_mode",),
        ),
        AttrSpec(
            field="swing_mode",
            attr_keys=("swing_mode",),
        ),
        AttrSpec(
            field="swing_horizontal_mode",
            attr_keys=("swing_horizontal_mode",),
        ),
        # ``preserve_on_missing`` keeps the per-category defaults each
        # subclass passes to ``__init__`` (a boiler runs 25…80 °C, an AC
        # 16…32): an HA entity that reports no ``min_temp`` / ``max_temp``
        # must not silently inherit the air-conditioner range and publish
        # a 60 °C boiler setpoint as a declared-range violation.
        AttrSpec(
            field="min_temp",
            attr_keys=("min_temp",),
            parser=_safe_float_parser,
            preserve_on_missing=True,
        ),
        AttrSpec(
            field="_target_temp_step",
            attr_keys=("target_temp_step",),
            parser=_parse_target_step,
            preserve_on_missing=True,
        ),
        AttrSpec(
            field="max_temp",
            attr_keys=("max_temp",),
            parser=_safe_float_parser,
            preserve_on_missing=True,
        ),
        AttrSpec(
            field="_target_humidity",
            # HA climate publishes target humidity as "humidity" (ATTR_HUMIDITY);
            # "target_humidity" is kept as a legacy fallback key.
            attr_keys=("humidity", "target_humidity"),
            parser=_safe_int_parser,
        ),
        AttrSpec(
            field="_preset_mode",
            attr_keys=("preset_mode",),
        ),
        AttrSpec(
            field="_preset_modes",
            converter=lambda attrs: attrs.get("preset_modes") or [],
            default=[],
        ),
        AttrSpec(
            field="_child_lock",
            attr_keys=("child_lock",),
            parser=_safe_bool_or_none,
        ),
    )

    def __init__(
        self,
        entity_data: dict,
        category: str = CLIMATE_CATEGORY,
        min_temp: float = 16.0,
        max_temp: float = 32.0,
        temp_step: int = 1,
    ) -> None:
        """Initialize climate entity.

        Args:
            entity_data: HA entity registry dict containing entity metadata.
            category: Sber device category (override in subclasses).
            min_temp: Minimum temperature default.
            max_temp: Maximum temperature default.
            temp_step: Temperature step for allowed_values (Sber spec varies by category).
        """
        super().__init__(category, entity_data)
        self.temp_step = temp_step
        self._target_temp_step: float | None = None
        self.current_state = False
        self.temperature: float | None = None
        self.target_temperature: float | None = None
        self.fan_modes: list[str] = []
        self.swing_modes: list[str] = []
        self.swing_horizontal_modes: list[str] = []
        self.hvac_modes: list[str] = []
        self.fan_mode: str | None = None
        self.swing_mode: str | None = None
        self.swing_horizontal_mode: str | None = None
        self.hvac_mode: str | None = None
        self.min_temp = min_temp
        self.max_temp = max_temp
        self._target_temp_high: float | None = None
        self._target_temp_low: float | None = None
        self._target_is_range: bool = False
        self._target_humidity: int | None = None
        self._preset_mode: str | None = None
        self._preset_modes: list[str] = []
        self._child_lock: bool | None = None

        # A partial state during startup may lack the registry's limits.
        # Seed only capabilities, without marking the device ready/online.
        capabilities = entity_data.get("capabilities")
        if isinstance(capabilities, Mapping):
            self._apply_attr_specs({key: capabilities.get(key) for key in ("min_temp", "max_temp", "target_temp_step")})

        self._refresh_profile()

    def fill_by_ha_state(self, ha_state: dict) -> None:
        """Parse HA state and update all climate attributes.

        Simple attribute extraction is handled declaratively via
        :attr:`ATTR_SPECS`.  State-derived values (``current_state``,
        ``hvac_mode``) remain here since they come from the top-level
        ``state`` field, not from ``attributes``.

        Args:
            ha_state: HA state dict with 'state' and 'attributes' keys.
                Attributes may include current_temperature, temperature,
                target_temp_high/target_temp_low (heat_cool range),
                fan_modes, swing_modes, swing_horizontal_modes,
                hvac_modes, humidity, preset_mode, preset_modes, etc.
        """
        super().fill_by_ha_state(ha_state)
        attrs = ha_state.get("attributes", {})
        self._apply_attr_specs(attrs)

        # heat_cool thermostats publish temperature=None plus a
        # target_temp_high/target_temp_low range.  Sber has no range
        # feature, so expose the range midpoint as hvac_temp_set.
        # Keyed on the raw attrs, not on ``self.target_temperature``:
        # that field is now preserved across states, so a thermostat
        # switching heat → heat_cool would otherwise keep publishing the
        # stale single setpoint instead of the new range.
        self._target_is_range = False
        if (
            _finite_float_parser(attrs.get("temperature")) is None
            and self._target_temp_high is not None
            and self._target_temp_low is not None
        ):
            self.target_temperature = (self._target_temp_high + self._target_temp_low) / 2
            self._target_is_range = True

        self.hvac_mode = ha_state.get("state")
        self._refresh_profile()

    def _refresh_profile(self) -> None:
        """Bind parsed HA attributes and category defaults into one immutable snapshot."""
        interval = None
        if self._target_is_range and self._target_temp_low is not None and self._target_temp_high is not None:
            interval = (self._target_temp_low, self._target_temp_high)
        self._snapshot = ClimateSnapshot(
            setpoint=Setpoint(
                self.category, self.min_temp, self.max_temp, self._target_temp_step, self.temp_step, interval
            ),
            mode=self.hvac_mode,
            modes=tuple(self.hvac_modes),
            preset=self._preset_mode,
            presets=tuple(self._preset_modes),
            fan_mode=self.fan_mode,
            fan_modes=tuple(self.fan_modes),
            swing_mode=self.swing_mode,
            swing_modes=tuple(self.swing_modes),
            horizontal_mode=self.swing_horizontal_mode,
            horizontal_modes=tuple(self.swing_horizontal_modes),
            current=self.temperature,
            target=self.target_temperature,
            humidity=self._target_humidity,
            domain=self.get_entity_domain(),
        )
        self._profile = self._snapshot.profile()
        self.current_state = self._profile.read()["on_off"]

    def _create_features_list(self) -> list[str]:
        """Keep the original order of the core climate features."""
        features = [*super()._create_features_list(), "on_off", "temperature"]
        features.extend(key for key in self._profile.describe() if key not in features)
        return features

    def create_allowed_values_list(self) -> dict[str, dict]:
        """Advertise only the selected options and temperature grid."""
        return profile_parameters(self._profile, self.get_final_features_list())

    def _build_current_state(self) -> dict[str, dict]:
        """Serialize readings from the same profile that describes this HA device."""
        states = [make_state_for("online", self._is_online)]
        states.extend(make_state_for(key, value) for key, value in self._profile.read(report=True).items())
        return {self.entity_id: {"states": states}}

    @property
    def _cmd_handlers(self) -> dict[str, Callable[[dict], list[CommandResult]]]:
        """Keep historical MQTT command names while respecting explicit removals."""
        return {key: partial(self._command, key) for key in CLIMATE_COMMANDS if key not in self.removed_features}

    def _command(self, key: str, packet: dict) -> list[CommandResult]:
        """Decode a C2C value and target the original domain even after a manual override."""
        if key in ("on_off", "hvac_night_mode"):
            if packet.get("type", "BOOL" if key == "hvac_night_mode" else None) != "BOOL":
                return []
            value = packet.get("bool_value", False)
        elif key == "hvac_temp_set":
            temp = _command_temperature(packet)
            if temp is None:
                return []
            value = int(temp) if temp.is_integer() else temp
        elif key == "hvac_humidity_set":
            value = _safe_clamped_int_parser(packet.get("integer_value"), 0, 100)
        else:
            value = packet.get("enum_value")
        call = self._profile.action(key, value)
        if call is None:
            call = self._snapshot.legacy_action(key, value)
        if call is None:
            return []
        return [self._build_service_call(self.get_entity_domain(), call.service, self.entity_id, call.data or None)]
