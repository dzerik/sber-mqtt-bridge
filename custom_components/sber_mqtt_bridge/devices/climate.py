"""Sber Climate (AC) entity -- maps HA climate entities to Sber hvac_ac category."""

from __future__ import annotations

import logging
import math
from collections.abc import Callable, Iterable, Mapping
from typing import ClassVar

from ..sber_constants import SberFeature, SberValueType
from ..sber_models import make_bool_value, make_enum_value, make_integer_value, make_state
from .base_entity import (
    ROLE_TEMPERATURE,
    AttrSpec,
    BaseEntity,
    CommandResult,
    _safe_clamped_int_parser,
    _safe_float_parser,
    _safe_int_parser,
)
from .utils.documented_range import clamp_to_bounds, documented_bounds, documented_integer_bounds

_LOGGER = logging.getLogger(__name__)

CLIMATE_CATEGORY = "hvac_ac"
"""Sber device category for air conditioner / HVAC entities."""

# HA hvac_mode → Sber hvac_work_mode mapping
HA_TO_SBER_WORK_MODE: dict[str, str] = {
    "cool": "cooling",
    "heat": "heating",
    "dry": "dehumidification",
    "fan_only": "ventilation",
    "heat_cool": "auto",
    "auto": "auto",
    "eco": "eco",
}
"""Map HA HVAC modes to Sber work mode enum values.

'off' is excluded — use on_off.
HA *presets* reach the same feature through
:data:`PRESET_TO_SBER_WORK_MODE`.
"""

PRESET_TO_SBER_WORK_MODE: dict[str, str] = {
    "boost": "turbo",
    "sleep": "comfortable_sleep",
    "eco": "eco",
}
"""Map HA ``preset_mode`` values onto documented ``hvac_work_mode`` values.

A preset is not an HVAC mode, but Sber's work-mode vocabulary covers the
three that matter, so they are reported here rather than dropped.

Every value is taken from the documented vocabulary
(``FEATURE_ENUM_VALUES["hvac_work_mode"]``: ``air_purification, auto,
comfortable_sleep, cooling, dehumidification, eco, fast_cooling,
fast_heating, heating, self_cleaning, turbo, ventilation``).  ``sleep``
and ``eco`` both used to publish ``quiet``, which belongs to a *different*
function — ``hvac_air_flow_power`` — and is absent from this one, so the
cloud could not route it and the app's mode control went dead.  ``eco``
was the worse half of that bug: Sber documents ``eco`` itself, and it was
being replaced by a value that does not exist here.
"""

SBER_WORK_MODE_TO_PRESET: dict[str, str] = {sber: ha for ha, sber in PRESET_TO_SBER_WORK_MODE.items()}
"""Reverse of :data:`PRESET_TO_SBER_WORK_MODE`, for inbound commands."""

SBER_TO_HA_WORK_MODE: dict[str, str] = {
    "cooling": "cool",
    "heating": "heat",
    "dehumidification": "dry",
    "ventilation": "fan_only",
    "auto": "auto",
    "eco": "eco",
}
"""Reverse mapping: Sber work mode → HA hvac_mode.

Note: kept as a separate literal (not auto-generated) because
``HA_TO_SBER_WORK_MODE`` has ``heat_cool`` and ``auto`` both mapping to
``auto`` — a naive reverse would lose ``heat_cool``.  The reverse here
prefers the canonical HA mode for each Sber value.
"""

# HA swing_mode → Sber hvac_air_flow_direction mapping
# TODO: Sber docs list "up/down/left/right" as default values, but real AC
# devices use "no/vertical/horizontal/rotation/swing/auto". Verify with
# actual Sber cloud responses via DevTools raw JSON inspection.
HA_TO_SBER_SWING: dict[str, str] = {
    "off": "no",
    "vertical": "vertical",
    "horizontal": "horizontal",
    "both": "rotation",
    "swing": "swing",
    "auto": "auto",
}
"""Map HA swing modes to Sber air flow direction values."""

SBER_TO_HA_SWING: dict[str, str] = {v: k for k, v in HA_TO_SBER_SWING.items()}
"""Reverse mapping: Sber swing → HA swing_mode."""

# HA hvac_mode → Sber hvac_thermostat_mode mapping (for boiler, underfloor, heater)
HA_TO_SBER_THERMOSTAT_MODE: dict[str, str] = {
    "heat": "heating",
    "auto": "auto",
    "heat_cool": "auto",
}
"""Map HA HVAC modes to Sber thermostat mode enum values (simpler devices).

The documented vocabulary is wider (``auto, cooling, eco, fast_cooling,
fast_heating, heating, turbo``), but the three categories that use this
function — ``hvac_boiler``, ``hvac_heater``, ``hvac_underfloor_heating``
— are heating appliances, so only the heating half is mapped.  A device
that also cools therefore declares the feature from its ``heat`` mode
and publishes nothing while it sits in ``cool``; that is the same shape
as the documented ``off`` compromise below, and mapping ``cool`` instead
would rewrite ``allowed_values`` (hence ``model.id``) for exactly those
devices and re-register them in the cloud without their room (issue #44).
"""

SBER_TO_HA_THERMOSTAT_MODE: dict[str, str] = {
    "heating": "heat",
    "auto": "auto",
}
"""Reverse mapping: Sber thermostat mode → HA hvac_mode.

Kept as explicit literal for the same reason as ``SBER_TO_HA_WORK_MODE``:
``heat_cool`` and ``auto`` both forward-map to ``auto``.
"""

# HA fan_mode → Sber hvac_air_flow_power mapping
# Sber standard values: auto, low, medium, high, turbo, quiet
HA_TO_SBER_FAN_MODE: dict[str, str] = {
    "auto": "auto",
    "low": "low",
    "medium": "medium",
    "mid": "medium",
    "high": "high",
    "turbo": "turbo",
    "quiet": "quiet",
    "silent": "quiet",
    "sleep": "quiet",
    "strong": "turbo",
    "boost": "turbo",
    "max": "turbo",
    "min": "low",
    "1": "quiet",
    "2": "low",
    "3": "medium",
    "4": "high",
    "5": "turbo",
}
"""Map HA fan modes to Sber air flow power enum values."""


def _finite_float_parser(value: object) -> float | None:
    """Parse a value to float, returning None for non-finite results (NaN, Inf)."""
    parsed = _safe_float_parser(value)
    if parsed is not None and math.isfinite(parsed):
        return parsed
    return None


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


def _norm_mode(value: object) -> str | None:
    """Return a lowercased HA mode string, or ``None`` for non-strings.

    HA mode vocabularies (``fan_modes``, ``swing_modes``, ``preset_modes``)
    are free-form: plenty of integrations publish ``"Auto"`` / ``"Low"`` /
    ``"Boost"`` where the documentation uses lowercase.
    """
    return value.lower() if isinstance(value, str) else None


def _lookup_ci(mapping: dict[str, str], value: object) -> str | None:
    """Look up a HA mode in a HA→Sber mapping, ignoring letter case.

    A case-sensitive lookup made a whole function vanish from the device
    model: ``fan_modes = ["Auto", "Low", "High"]`` mapped to nothing, so
    ``hvac_air_flow_power`` was neither declared nor published and the fan
    control disappeared from the app.

    Args:
        mapping: HA mode → Sber enum value map.
        value: Raw HA mode string as published by the integration.

    Returns:
        Sber enum value, or ``None`` when the mode has no known mapping.
    """
    normalized = _norm_mode(value)
    if normalized is None:
        return None
    if value in mapping:
        return mapping[str(value)]
    return mapping.get(normalized)


def _match_ha_mode(candidates: Iterable[object] | None, wanted: str) -> str | None:
    """Return the device's own spelling of ``wanted`` among ``candidates``.

    Inbound Sber commands reverse-map to canonical lowercase HA names, but
    the service call must carry the exact string the integration published
    (``"Low"``, not ``"low"``) or it rejects the call.

    Args:
        candidates: HA mode list as published by the entity.
        wanted: Canonical (lowercase) HA mode name.

    Returns:
        The matching element of ``candidates``, or ``None`` when absent.
    """
    for candidate in candidates or ():
        if _norm_mode(candidate) == wanted.lower():
            return str(candidate)
    return None


class ClimateEntity(BaseEntity):
    """Sber climate entity for air conditioner control.

    Maps HA climate entities to the Sber 'hvac_ac' category with support for:
    - On/off control
    - Temperature reading and target temperature setting
    - Fan mode, swing mode, and HVAC work mode selection
    - Allowed values for dynamic enum features

    Subclasses override class-level flags to restrict features per Sber spec:
    - ``_supports_fan``: include hvac_air_flow_power (default True for AC)
    - ``_supports_swing``: include hvac_air_flow_direction (default True for AC)
    - ``_supports_work_mode``: include hvac_work_mode (default True for AC)
    - ``_supports_thermostat_mode``: include hvac_thermostat_mode (default False)

    Every command handler targets the entity in **its own** HA domain
    (:meth:`get_entity_domain`) instead of a hard-coded ``climate``:
    :class:`~.hvac_boiler.HvacBoilerEntity` inherits this class but is
    registered for the ``water_heater`` domain, and any entity can be
    forced into a climate category through a user type override.  For a
    ``climate.*`` entity the emitted calls are unchanged.
    """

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

    _supports_fan: bool = True
    _supports_swing: bool = True
    _supports_work_mode: bool = True
    _supports_thermostat_mode: bool = False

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
        self.temperature = None
        self.target_temperature = None
        self.fan_modes: list[str] = []
        self.swing_modes: list[str] = []
        self.swing_horizontal_modes: list[str] = []
        self.hvac_modes: list[str] = []
        self.fan_mode = None
        self.swing_mode = None
        self.swing_horizontal_mode = None
        self.hvac_mode = None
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
        if self.category in self._HEATING_CATEGORIES and isinstance(capabilities, Mapping):
            self._apply_attr_specs({key: capabilities.get(key) for key in ("min_temp", "max_temp", "target_temp_step")})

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

        # Derive on/off state and hvac_mode from top-level state string
        self.current_state = ha_state.get("state", "off") != "off"
        self.hvac_mode = ha_state.get("state")

    def _create_features_list(self) -> list[str]:
        """Return Sber feature list based on available climate capabilities.

        Dynamically includes fan, swing, HVAC mode, humidity, and night mode
        features only when the HA entity supports them.

        Returns:
            List of Sber feature strings supported by this entity.
        """
        features = [*super()._create_features_list(), "on_off", "temperature"]
        if self._temp_set_grid() is not None:
            features.append("hvac_temp_set")
        if self._supports_swing and (self._mapped_swing_values() or self._uses_horizontal_swing):
            features.append("hvac_air_flow_direction")
        if self._supports_fan and self._mapped_fan_values():
            features.append("hvac_air_flow_power")
        if self._supports_work_mode and self._mapped_work_modes():
            features.append("hvac_work_mode")
        if self._supports_thermostat_mode and self._mapped_thermostat_modes():
            features.append("hvac_thermostat_mode")
        if self._target_humidity is not None and self.category in self._HUMIDITY_SET_CATEGORIES:
            features.append("hvac_humidity_set")
        if self._has_night_mode and self.category in self._NIGHT_MODE_CATEGORIES:
            features.append("hvac_night_mode")
        return features

    _HEATING_CATEGORIES = frozenset({"hvac_radiator", "hvac_heater", "hvac_underfloor_heating"})
    """Climate devices with an optional, whole-degree heating setpoint."""

    _NIGHT_MODE_CATEGORIES = frozenset({"hvac_ac"})
    """Sber climate categories whose spec includes ``hvac_night_mode``."""

    _HUMIDITY_SET_CATEGORIES = frozenset({"hvac_ac", "hvac_humidifier"})
    """Sber climate categories whose spec includes ``hvac_humidity_set``.

    A boiler, a heater, a radiator and underfloor heating have no
    humidity row in their "Доступные функции устройства" tables — they
    are heat sources, not humidity control.  Home Assistant nonetheless
    reports a ``humidity`` attribute on many ``climate`` entities, and up
    to 1.50 that attribute alone was enough to put ``hvac_humidity_set``
    into the model of all four.  A model carrying a function outside its
    category's table can be rejected by the cloud as a whole, so the user
    lost the radiator rather than a slider."""

    @staticmethod
    def _mapped_values(mapping: dict[str, str], ha_modes: Iterable[object] | None) -> list[str]:
        """Return de-duplicated Sber enum values for the mappable HA modes.

        Lookups ignore letter case (``"Auto"`` is the same mode as
        ``"auto"``), unmapped HA modes are dropped — device-specific HA
        strings must not leak into Sber enum_values (issue #44 audit).

        Args:
            mapping: HA mode → Sber enum value map.
            ha_modes: HA mode list as published by the entity.

        Returns:
            Sber enum values in first-seen order.
        """
        mapped = (_lookup_ci(mapping, m) for m in ha_modes or [])
        return list(dict.fromkeys(v for v in mapped if v is not None))

    def _mapped_fan_values(self) -> list[str]:
        """Return Sber enum values for fan modes with a known mapping."""
        return self._mapped_values(HA_TO_SBER_FAN_MODE, self.fan_modes)

    def _mapped_swing_values(self) -> list[str]:
        """Return Sber enum values for vertical swing modes with a known mapping."""
        return self._mapped_values(HA_TO_SBER_SWING, self.swing_modes)

    def _mapped_work_modes(self) -> list[str]:
        """Return Sber enum values for hvac modes mappable to hvac_work_mode."""
        return self._mapped_values(HA_TO_SBER_WORK_MODE, self.hvac_modes)

    def _mapped_thermostat_modes(self) -> list[str]:
        """Return Sber enum values for hvac modes mappable to hvac_thermostat_mode."""
        return self._mapped_values(HA_TO_SBER_THERMOSTAT_MODE, self.hvac_modes)

    def _mapped_horizontal_swing_values(self) -> list[str]:
        """Return Sber enum values for horizontal swing modes with a known mapping.

        Unlike vertical ``swing_modes`` (which pass unmapped values through),
        horizontal modes without a Sber mapping are dropped — Sber enum values
        must not be invented from device-specific HA strings like ``"on"``.

        Returns:
            De-duplicated list of mapped Sber air flow direction values.
        """
        return self._mapped_values(HA_TO_SBER_SWING, self.swing_horizontal_modes)

    @property
    def _uses_horizontal_swing(self) -> bool:
        """Check if horizontal swing is used as the air flow direction source.

        Horizontal-only devices (HA 2024.12+) publish ``swing_horizontal_modes``
        without ``swing_modes``.  The fallback is active only when no vertical
        swing modes exist and at least one horizontal mode maps to a Sber value.

        Returns:
            True when hvac_air_flow_direction should be driven by
            ``swing_horizontal_mode`` / ``set_swing_horizontal_mode``.
        """
        return not self.swing_modes and bool(self._mapped_horizontal_swing_values())

    @property
    def _has_night_mode(self) -> bool:
        """Check if the entity supports night/sleep preset mode.

        Returns:
            True if preset_modes contains 'sleep' or 'night'.
        """
        return any(_match_ha_mode(self._preset_modes, m) for m in ("sleep", "night"))

    def create_allowed_values_list(self) -> dict[str, dict]:
        """Build allowed values map for enum-based and integer-based features.

        Returns:
            Dict mapping feature key to its allowed values descriptor.
        """
        allowed: dict[str, dict] = {}
        sber_fans = self._mapped_fan_values()
        if self._supports_fan and sber_fans:
            allowed["hvac_air_flow_power"] = {
                "type": "ENUM",
                "enum_values": {"values": sber_fans},
            }
        sber_swings = self._mapped_swing_values()
        if self._supports_swing and sber_swings:
            allowed["hvac_air_flow_direction"] = {
                "type": "ENUM",
                "enum_values": {"values": sber_swings},
            }
        elif self._supports_swing and self._uses_horizontal_swing:
            allowed["hvac_air_flow_direction"] = {
                "type": "ENUM",
                "enum_values": {"values": self._mapped_horizontal_swing_values()},
            }
        sber_work = self._mapped_work_modes()
        if self._supports_work_mode and sber_work:
            allowed["hvac_work_mode"] = {"type": "ENUM", "enum_values": {"values": sber_work}}
        sber_thermo = self._mapped_thermostat_modes()
        if self._supports_thermostat_mode and sber_thermo:
            allowed["hvac_thermostat_mode"] = {
                "type": "ENUM",
                "enum_values": {"values": sber_thermo},
            }
        grid = self._temp_set_grid()
        if grid is None:
            return allowed
        low, high, step = grid
        allowed["hvac_temp_set"] = {
            "type": "INTEGER",
            "integer_values": {
                "min": str(low),
                "max": str(high),
                "step": str(step),
            },
        }
        return allowed

    def _temp_set_bounds(self) -> tuple[int, int]:
        """Return the ``hvac_temp_set`` range this entity may declare.

        The HA entity's own ``min_temp`` / ``max_temp`` intersected with
        what Sber documents for the category: ``allowed_values`` exists
        only to *narrow* a documented range, so an HA thermostat
        advertising 75 °C must not turn into a model that promises the
        cloud 75 °C when the function page stops at 50.  ``hvac_boiler``
        keeps its hotter ceiling because Sber's own reference boiler
        declares it — see
        :func:`~.utils.documented_range.documented_bounds`.

        Returns:
            ``(min, max)`` in whole degrees, inside the documented range.
        """
        return documented_integer_bounds(self.category, "hvac_temp_set", self.min_temp, self.max_temp)

    def _on_heating_grid(self, temperature: float) -> bool:
        """Check the device's original step, anchored at the HA minimum."""
        if not self.min_temp <= temperature <= self.max_temp:
            return False
        step = self._target_temp_step
        if step is None:
            return float(temperature).is_integer()
        return abs(math.remainder(temperature - self.min_temp, step)) < 1e-7

    def _temp_set_grid(self) -> tuple[int, int, int] | None:
        """Return the common integer setpoints for the published model and state.

        Returns:
            Inclusive minimum, maximum and increment. Heating categories
            may omit the optional setpoint when no adjustment is possible.
        """
        low, high = self._temp_set_bounds()
        if self.category not in self._HEATING_CATEGORIES:
            return low, high, self.temp_step

        # The documented range is at most 46 whole degrees. Check those
        # degrees against HA's original origin, even when Sber clips it.
        # For example 5 + n * 1.5 permits 5, 8, 11, ... but not 6 or 7.
        points = [degree for degree in range(low, high + 1) if self._on_heating_grid(degree)]
        if len(points) < 2:
            return None
        return points[0], points[-1], points[1] - points[0]

    def _build_current_state(self) -> dict[str, dict]:
        """Build Sber current state payload with all climate attributes.

        Includes online, on_off, temperature, target temperature, fan mode,
        swing mode, HVAC work mode, target humidity, and night mode
        when values are available.

        Per Sber specification:
        - ``temperature`` uses x10 encoding (e.g. 22.0C -> 220)
        - ``hvac_temp_set`` uses whole degrees (e.g. 22.0C -> 22)
        - All ``integer_value`` fields are serialized as strings.

        Returns:
            Dict mapping entity_id to its Sber state representation.
        """
        states = [
            make_state(SberFeature.ONLINE, make_bool_value(self._is_online)),
            make_state(SberFeature.ON_OFF, make_bool_value(self.current_state)),
        ]
        states.extend(self._state_temperature())
        states.extend(self._state_fan_with_presets())
        states.extend(self._state_swing())
        states.extend(self._state_work_mode_with_presets())
        states.extend(self._state_thermostat())
        states.extend(self._state_optional_flags())
        return {self.entity_id: {"states": states}}

    def _state_temperature(self) -> list:
        """Build temperature + hvac_temp_set state entries.

        Keep the obligatory AC setpoint even when HA has no current
        target. For heaters use the nearest advertised whole degree,
        omitting the optional setpoint if the device has no usable grid.
        """
        out: list = []
        if self.temperature is not None and math.isfinite(self.temperature):
            out.append(make_state(SberFeature.TEMPERATURE, make_integer_value(int(self.temperature * 10))))
        grid = self._temp_set_grid()
        if grid is None:
            return out
        target = self.target_temperature
        if target is None:
            target = self._fallback_target_temperature()
        low, high, step = grid
        target = clamp_to_bounds(target, (low, high))
        value = round(target)
        if self.category in self._HEATING_CATEGORIES and step > 1:
            value = low + round((target - low) / step) * step
        out.append(make_state(SberFeature.HVAC_TEMP_SET, make_integer_value(value)))
        return out

    def _clamp_temp_set(self, temperature: float) -> float:
        """Pull a setpoint into the range this entity declares to Sber.

        Args:
            temperature: Setpoint in whole-degree scale.

        Returns:
            The same value, or the nearest bound of :meth:`_temp_set_bounds`.
        """
        return clamp_to_bounds(temperature, self._temp_set_bounds())

    def _fallback_target_temperature(self) -> float:
        """Return a setpoint to publish when HA reports none.

        The current room temperature (clamped into the declared
        ``hvac_temp_set`` bounds) is the least surprising thing the app
        can show — "hold what you have" — and falls back to the low end
        of that range when even that is unknown.  Any value inside the
        declared range beats omitting an obligatory feature.

        Returns:
            Temperature in whole-degree scale, inside the declared range.
        """
        low, _high = self._temp_set_bounds()
        if self.temperature is not None and math.isfinite(self.temperature):
            return self._clamp_temp_set(self.temperature)
        return low

    def _state_fan_with_presets(self) -> list:
        """Build hvac_air_flow_power state entry, mapping HA presets to Sber turbo/quiet."""
        if not (self._supports_fan and self.fan_mode):
            return []
        fan_value = _lookup_ci(HA_TO_SBER_FAN_MODE, self.fan_mode)
        preset = _norm_mode(self._preset_mode)
        if preset == "boost":
            fan_value = "turbo"
        elif preset == "sleep" and not _match_ha_mode(self.fan_modes, "quiet"):
            fan_value = "quiet"
        if fan_value is None:
            # Unmapped device-specific fan mode — never leak raw HA strings
            # into a Sber enum state (issue #44 audit).
            return []
        return [make_state(SberFeature.HVAC_AIR_FLOW_POWER, make_enum_value(fan_value))]

    def _state_swing(self) -> list:
        """Build hvac_air_flow_direction state entry (if swing supported).

        Vertical ``swing_mode`` takes precedence; horizontal-only devices
        fall back to ``swing_horizontal_mode`` (only when it maps to a
        known Sber value).
        """
        if not self._supports_swing:
            return []
        if self.swing_modes and self.swing_mode:
            sber_swing = _lookup_ci(HA_TO_SBER_SWING, self.swing_mode)
            if sber_swing is None:
                # Unmapped swing mode — do not leak raw HA strings (issue #44 audit).
                return []
            return [make_state(SberFeature.HVAC_AIR_FLOW_DIRECTION, make_enum_value(sber_swing))]
        if self._uses_horizontal_swing and self.swing_horizontal_mode:
            sber_swing = _lookup_ci(HA_TO_SBER_SWING, self.swing_horizontal_mode)
            if sber_swing:
                return [make_state(SberFeature.HVAC_AIR_FLOW_DIRECTION, make_enum_value(sber_swing))]
        return []

    def _state_work_mode_with_presets(self) -> list:
        """Build the ``hvac_work_mode`` state entry.

        An active HA preset takes precedence over the plain HVAC mode when
        it names something Sber's work-mode vocabulary can express (see
        :data:`PRESET_TO_SBER_WORK_MODE`); otherwise the HVAC mode is used.

        Returns:
            Single-element list with the state entry, or empty when the
            device has no work mode to report.
        """
        if not (self._supports_work_mode and self.hvac_mode and _norm_mode(self.hvac_mode) != "off"):
            return []
        sber_mode = _lookup_ci(PRESET_TO_SBER_WORK_MODE, self._preset_mode)
        if sber_mode is None:
            sber_mode = _lookup_ci(HA_TO_SBER_WORK_MODE, self.hvac_mode)
        if not sber_mode:
            return []
        return [make_state(SberFeature.HVAC_WORK_MODE, make_enum_value(sber_mode))]

    def _state_thermostat(self) -> list:
        """Build hvac_thermostat_mode state entry (if supported).

        The feature is documented as holding the device's state, so a
        category that declares it must publish it — see
        :data:`HA_TO_SBER_THERMOSTAT_MODE` for the vocabulary.  A device
        that is off is the one documented exception: Sber's thermostat
        vocabulary has no "off" value at all, and ``on_off`` carries it.
        """
        if not (self._supports_thermostat_mode and self.hvac_mode and _norm_mode(self.hvac_mode) != "off"):
            return []
        sber_mode = _lookup_ci(HA_TO_SBER_THERMOSTAT_MODE, self.hvac_mode)
        declared = self._mapped_thermostat_modes()
        if sber_mode is None and _norm_mode(self.hvac_mode) == "on" and "heating" in declared:
            # A bare "on" (water_heater's STATE_ON, and custom climate
            # integrations that report it) says nothing about the mode, but
            # these three categories are heating appliances: on means heating.
            # Guarded by the declared enum values so the publish can never
            # carry a value outside the device's own allowed_values.
            sber_mode = "heating"
        if not sber_mode or sber_mode not in declared:
            return []
        return [make_state(SberFeature.HVAC_THERMOSTAT_MODE, make_enum_value(sber_mode))]

    def _state_optional_flags(self) -> list:
        """Build optional state entries: humidity_set, night_mode, child_lock.

        ``hvac_humidity_set`` is published only by the categories whose
        Sber page has it (:attr:`_HUMIDITY_SET_CATEGORIES`) and is clamped
        into its documented 30…90 %: an HA climate reporting 0 % target
        humidity (the usual value when it has no humidity control at all)
        would otherwise publish a number the cloud is not promised to
        handle.
        """
        out: list = []
        if self._target_humidity is not None and self.category in self._HUMIDITY_SET_CATEGORIES:
            humidity = clamp_to_bounds(
                float(self._target_humidity),
                documented_bounds(self.category, "hvac_humidity_set"),
            )
            out.append(make_state(SberFeature.HVAC_HUMIDITY_SET, make_integer_value(round(humidity))))
        if self._has_night_mode and self.category in self._NIGHT_MODE_CATEGORIES:
            is_night = _norm_mode(self._preset_mode) in ("sleep", "night")
            out.append(make_state(SberFeature.HVAC_NIGHT_MODE, make_bool_value(is_night)))
        # child_lock is NOT published: the Sber spec has no child_lock for any
        # hvac_* category (only socket/kettle/vacuum_cleaner) — issue #44 audit.
        return out

    @property
    def _cmd_handlers(self) -> dict[str, Callable[[dict], list[CommandResult]]]:
        """Return dispatch map from Sber feature key to handler method."""
        return {
            SberFeature.ON_OFF: self._cmd_on_off,
            SberFeature.HVAC_TEMP_SET: self._cmd_temp_set,
            SberFeature.HVAC_AIR_FLOW_POWER: self._cmd_air_flow_power,
            SberFeature.HVAC_AIR_FLOW_DIRECTION: self._cmd_air_flow_direction,
            SberFeature.HVAC_WORK_MODE: self._cmd_work_mode,
            SberFeature.HVAC_THERMOSTAT_MODE: self._cmd_thermostat_mode,
            SberFeature.HVAC_HUMIDITY_SET: self._cmd_humidity_set,
            SberFeature.HVAC_NIGHT_MODE: self._cmd_night_mode,
        }

    def _cmd_on_off(self, value: dict) -> list[CommandResult]:
        """Handle ``on_off``: turn the appliance on / off in its own HA domain."""
        if value.get("type") != SberValueType.BOOL:
            return []
        on = value.get("bool_value", False)
        return [self._build_on_off_service_call(self.entity_id, self.get_entity_domain(), on)]

    def _heating_command_temperature(self, value: dict) -> float | None:
        """Accept exact HA setpoints without widening Sber's published INTEGER model."""
        # Real Sber Cloud ``down/commands`` payloads serialize both
        # ``integer_value`` and ``float_value`` together (#101), e.g.:
        # - ``{"type": "INTEGER", "float_value": 27, "integer_value": "27"}``
        # - ``{"type": "INTEGER", "float_value": 25.5, "integer_value": "25"}`` (#92)
        # - unused protobuf wire field set to 0 alongside the active value.
        # Still reject mismatched types, scaled integers, and conflicting pairs.
        has_float = "float_value" in value
        has_int = "integer_value" in value
        if isinstance(value.get("float_value"), bool) or isinstance(value.get("integer_value"), bool):
            return None
        if not has_float and not has_int:
            return None

        val_type = value.get("type")
        if has_float and not has_int:
            if val_type not in (None, "FLOAT"):
                return None
            temp = _safe_float_parser(value["float_value"])
        elif has_int and not has_float:
            if val_type not in (None, "INTEGER"):
                return None
            temp = _safe_float_parser(value["integer_value"])
        else:
            if val_type not in ("INTEGER", "FLOAT"):
                return None
            f_val = _safe_float_parser(value["float_value"])
            i_val = _safe_float_parser(value["integer_value"])
            if f_val is None or i_val is None or not i_val.is_integer():
                return None
            if f_val == i_val:
                temp = f_val
            elif val_type == "INTEGER" and f_val == 0.0:
                temp = i_val
            elif (val_type == "FLOAT" and i_val == 0.0) or math.trunc(f_val) == i_val:
                temp = f_val
            else:
                return None

        if temp is None or not self._on_heating_grid(temp) or self._temp_set_grid() is None:
            return None
        bounds = documented_bounds(self.category, "hvac_temp_set")
        if bounds is not None and not bounds[0] <= temp <= bounds[1]:
            return None
        return temp

    def _cmd_temp_set(self, value: dict) -> list[CommandResult]:
        """Handle ``hvac_temp_set``: single target or heat_cool range shift.

        For heat_cool thermostats (target derived from a
        ``target_temp_high``/``target_temp_low`` range) the range is shifted
        so its midpoint lands on the requested temperature while its width
        is preserved.  Otherwise a plain ``temperature`` is sent.

        Args:
            value: Sber setpoint in degrees, possibly fractional for heating.

        Returns:
            Single ``set_temperature`` service call, or empty list on bad input.
        """
        if self.category in self._HEATING_CATEGORIES:
            temp = self._heating_command_temperature(value)
        else:
            temp = _safe_float_parser(value.get("integer_value"))
        if temp is None:
            return []
        domain = self.get_entity_domain()
        if self._target_is_range and self._target_temp_high is not None and self._target_temp_low is not None:
            midpoint = (self._target_temp_high + self._target_temp_low) / 2
            delta = temp - midpoint
            return [
                self._build_service_call(
                    domain,
                    "set_temperature",
                    self.entity_id,
                    {
                        "target_temp_high": self._target_temp_high + delta,
                        "target_temp_low": self._target_temp_low + delta,
                    },
                )
            ]
        return [self._build_service_call(domain, "set_temperature", self.entity_id, {"temperature": temp})]

    def _cmd_air_flow_power(self, value: dict) -> list[CommandResult]:
        """Handle fan speed: prefer ``set_fan_mode``, fall back to presets."""
        sber_mode = value.get("enum_value")
        if not sber_mode:
            return []
        # Reverse map: find the HA fan_mode (in the device's own spelling)
        # that maps to this Sber mode.
        ha_fan = None
        for fm in self.fan_modes or []:
            if (_lookup_ci(HA_TO_SBER_FAN_MODE, fm) or _norm_mode(fm)) == sber_mode:
                ha_fan = str(fm)
                break
        if not self.fan_modes:
            ha_fan = sber_mode
        domain = self.get_entity_domain()
        if ha_fan:
            return [self._build_service_call(domain, "set_fan_mode", self.entity_id, {"fan_mode": ha_fan})]
        # Fallback: turbo / quiet → preset_mode
        preset = self._sber_fan_mode_to_preset(sber_mode)
        if preset is not None:
            return [self._build_service_call(domain, "set_preset_mode", self.entity_id, {"preset_mode": preset})]
        return []

    def _sber_fan_mode_to_preset(self, sber_mode: str) -> str | None:
        """Map Sber turbo/quiet modes to HA preset names when available."""
        if sber_mode == "turbo":
            return _match_ha_mode(self._preset_modes, "boost")
        if sber_mode == "quiet":
            return _match_ha_mode(self._preset_modes, "sleep")
        return None

    def _cmd_air_flow_direction(self, value: dict) -> list[CommandResult]:
        """Handle ``hvac_air_flow_direction``: vertical swing first, horizontal fallback.

        Args:
            value: Sber command value dict with ``enum_value``.

        Returns:
            Single ``set_swing_mode`` / ``set_swing_horizontal_mode`` service
            call, or empty list when the mode is unknown or unsupported.
        """
        sber_swing = value.get("enum_value")
        if not sber_swing:
            return []
        ha_swing = SBER_TO_HA_SWING.get(sber_swing)
        if not ha_swing:
            return []
        domain = self.get_entity_domain()
        if self._uses_horizontal_swing:
            actual = _match_ha_mode(self.swing_horizontal_modes, ha_swing)
            if actual is None:
                return []
            return [
                self._build_service_call(
                    domain,
                    "set_swing_horizontal_mode",
                    self.entity_id,
                    {"swing_horizontal_mode": actual},
                )
            ]
        actual = _match_ha_mode(self.swing_modes, ha_swing)
        if self.swing_modes and actual is None:
            return []
        return [self._build_service_call(domain, "set_swing_mode", self.entity_id, {"swing_mode": actual or ha_swing})]

    def _cmd_work_mode(self, value: dict) -> list[CommandResult]:
        """Handle ``hvac_work_mode``: prefer ``set_hvac_mode``, fall back to presets.

        A real HVAC mode is the stronger reading and is tried first: a
        thermostat that declares an ``eco`` hvac_mode means it literally,
        while ``eco`` can *also* arrive from the preset side.  Values with
        no HVAC mode at all (``turbo``, ``comfortable_sleep``) fall through
        to the preset the state side derived them from.

        Args:
            value: Sber command value dict with ``enum_value``.

        Returns:
            Single service call, or empty list when nothing on this device
            can express the requested mode.
        """
        sber_mode = value.get("enum_value")
        if not sber_mode:
            return []
        domain = self.get_entity_domain()
        ha_mode = SBER_TO_HA_WORK_MODE.get(sber_mode)
        actual = _match_ha_mode(self.hvac_modes, ha_mode) if ha_mode else None
        if ha_mode and (not self.hvac_modes or actual):
            return [self._build_service_call(domain, "set_hvac_mode", self.entity_id, {"hvac_mode": actual or ha_mode})]
        preset = SBER_WORK_MODE_TO_PRESET.get(sber_mode)
        actual_preset = _match_ha_mode(self._preset_modes, preset) if preset else None
        if actual_preset is not None:
            return [self._build_service_call(domain, "set_preset_mode", self.entity_id, {"preset_mode": actual_preset})]
        return []

    def _cmd_thermostat_mode(self, value: dict) -> list[CommandResult]:
        """Handle ``hvac_thermostat_mode``: switch the HA hvac_mode."""
        sber_mode = value.get("enum_value")
        if not sber_mode:
            return []
        ha_mode = SBER_TO_HA_THERMOSTAT_MODE.get(sber_mode)
        if not ha_mode:
            return []
        actual = _match_ha_mode(self.hvac_modes, ha_mode)
        if self.hvac_modes and actual is None:
            return []
        return [
            self._build_service_call(
                self.get_entity_domain(), "set_hvac_mode", self.entity_id, {"hvac_mode": actual or ha_mode}
            )
        ]

    def _cmd_humidity_set(self, value: dict) -> list[CommandResult]:
        humidity = _safe_clamped_int_parser(value.get("integer_value"), 0, 100)
        if humidity is None:
            return []
        return [
            self._build_service_call(self.get_entity_domain(), "set_humidity", self.entity_id, {"humidity": humidity})
        ]

    def _cmd_night_mode(self, value: dict) -> list[CommandResult]:
        """Handle ``hvac_night_mode``: toggle sleep/night preset."""
        night_on = value.get("bool_value", False)
        presets = self._preset_modes or []
        domain = self.get_entity_domain()
        if night_on:
            preset = _match_ha_mode(presets, "sleep") or _match_ha_mode(presets, "night") or "night"
            return [self._build_service_call(domain, "set_preset_mode", self.entity_id, {"preset_mode": preset})]
        # Turn off: fall back to first non-night preset or "none"
        normal_presets = [p for p in presets if _norm_mode(p) not in ("sleep", "night")]
        if _match_ha_mode(presets, "none") or normal_presets:
            fallback = normal_presets[0] if normal_presets else "none"
            return [self._build_service_call(domain, "set_preset_mode", self.entity_id, {"preset_mode": fallback})]
        _LOGGER.warning(
            "Cannot turn off night mode for %s: no non-night presets available",
            self.entity_id,
        )
        return []
