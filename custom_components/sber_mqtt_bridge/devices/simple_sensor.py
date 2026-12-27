"""Base class for read-only Sber sensors with a single value feature.

Provides shared implementations of ``process_cmd``,
``_create_features_list``, and ``_build_current_state`` so that concrete
sensor subclasses only need to define how their value is extracted and
formatted for the Sber protocol.

Supports optional ``battery_percentage`` feature when the HA entity
reports battery level via attributes.
"""

from __future__ import annotations

import logging
from abc import abstractmethod
from typing import ClassVar

from salute_c2c_spec._generated.obligatory_features import CATEGORY_OBLIGATORY_FEATURES
from salute_c2c_spec._generated.reference_values import FEATURE_ENUM_VALUES
from salute_c2c_spec.sber_models import make_bool_value, make_enum_value, make_state

from ..sber_constants import SberFeature
from .base_entity import SENSOR_LINK_ROLES, AttrSpec, BaseEntity
from .battery_signal_mixin import BATTERY_SIGNAL_ATTR_SPECS_PRESERVE, BatteryAndSignalLinkMixin

_LOGGER = logging.getLogger(__name__)

_SENSITIVITY_CATEGORIES = frozenset({"sensor_door", "sensor_gas", "sensor_pir", "sensor_temp"})
"""Sber categories whose page documents ``sensor_sensitive``.

Everything else — ``sensor_smoke``, ``sensor_water_leak`` — has no such
row in its "Доступные функции устройства" table.  Zigbee integrations
expose a ``sensitivity`` attribute on those sensors all the same, and up
to 1.50 the bridge turned it into a function of the model; a model with a
function outside its category's table can be rejected by the cloud as a
whole, which the user sees as a missing sensor rather than a missing
setting.  Default data for
:attr:`SimpleReadOnlySensor._supports_sensitivity`; subclasses override
the flag instead of editing this set."""


class SimpleReadOnlySensor(BatteryAndSignalLinkMixin, BaseEntity):
    """Base class for read-only sensors that expose a single Sber feature.

    Subclasses must define the class-level attributes ``_sber_value_key``
    and ``_sber_value_type``, and implement ``_get_sber_value`` to return
    the current sensor value in the appropriate Sber format.

    Optionally reports ``battery_percentage`` when the HA entity has
    a ``battery`` or ``battery_level`` attribute.
    """

    LINKABLE_ROLES = SENSOR_LINK_ROLES

    ATTR_SPECS: ClassVar[tuple[AttrSpec, ...]] = (*BATTERY_SIGNAL_ATTR_SPECS_PRESERVE,)

    _sber_value_key: str
    """Sber state key name (e.g., 'temperature', 'pir', 'water_leak')."""

    _sber_value_type: str
    """Sber value type string: 'INTEGER', 'BOOL', or 'ENUM'."""

    _unknown_is_online: bool = False
    """If True, HA ``unknown`` state is treated as online.

    Override to ``True`` in event-based sensors (binary_sensor) where
    ``unknown`` means "no event yet" rather than "device unreachable".
    """

    _TYPE_KEY_MAP: ClassVar[dict[str, str]] = {
        "INTEGER": "integer_value",
        "BOOL": "bool_value",
        "ENUM": "enum_value",
    }
    """Mapping from Sber value type to its JSON field name."""

    @property
    def _supports_sensitivity(self) -> bool:
        """Whether this sensor may advertise the Sber ``sensor_sensitive`` feature.

        Overridable capability flag (same pattern as ``_supports_*`` in
        :class:`~.on_off_entity.OnOffEntity`): the default derives from the
        category per :data:`_SENSITIVITY_CATEGORIES`, and a subclass may
        shadow it with a plain class attribute.

        Returns:
            True if the Sber spec includes ``sensor_sensitive`` here.
        """
        return self.category in _SENSITIVITY_CATEGORIES

    @property
    def _is_online(self) -> bool:
        """Check if sensor is online, respecting ``_unknown_is_online`` flag."""
        if self._unknown_is_online and self.state == "unknown":
            return True
        return super()._is_online

    @abstractmethod
    def _get_sber_value(self) -> int | bool | str:
        """Return the current sensor value formatted for the Sber protocol.

        Returns:
            The value matching ``_sber_value_type``:
            ``int`` for INTEGER, ``bool`` for BOOL, ``str`` for ENUM.
        """

    def __init__(self, category: str, entity_data: dict) -> None:
        """Initialize simple read-only sensor.

        Args:
            category: Sber device category string.
            entity_data: HA entity registry dict containing entity metadata.
        """
        super().__init__(category, entity_data)
        self._sensor_sensitive: str | None = None
        self._linked_entities: dict[str, str] = {}
        """Linked entity IDs by role: {role: entity_id}."""

    def fill_by_ha_state(self, ha_state: dict) -> None:
        """Parse HA state and update internal state including battery and signal.

        Battery (``battery`` / ``battery_level``) and signal strength
        (``signal_strength`` / ``rssi`` / ``linkquality``) are parsed via
        :class:`AttrSpec` with ``preserve_on_missing=True`` so that values
        injected by linked companion sensors via ``update_linked_data``
        are not clobbered on every primary state refresh.

        Sensor sensitivity (Aqara / Tuya) uses custom mapping logic that
        is not expressible through ``AttrSpec`` — kept imperative.

        Args:
            ha_state: HA state dict with 'state' and 'attributes' keys.
        """
        super().fill_by_ha_state(ha_state)
        attrs = ha_state.get("attributes", {})
        self._apply_attr_specs(attrs)
        self._sensor_sensitive = self._parse_sensitivity(attrs) if self._supports_sensitivity else None

    @staticmethod
    def _parse_sensitivity(attrs: dict) -> str | None:
        """Parse sensor sensitivity into a documented ``sensor_sensitive`` value.

        Sber documents exactly ``high``, ``low`` and ``medium``
        (:data:`FEATURE_ENUM_VALUES`), so those three pass through
        unchanged.  The mapping used to be inverted against the spec on
        both ends: it rewrote the documented ``medium`` into ``auto`` and
        let ``auto`` through, and ``auto`` is not a ``sensor_sensitive``
        value at all — the cloud cannot route it.  ``medium`` is the
        common case, since ZHA and zigbee2mqtt expose Aqara motion and
        door sensors as low/medium/high.

        ``auto`` from HA now yields ``None``: silence is honest, whereas
        folding it onto one of the three levels would report a
        sensitivity the device never claimed.

        Args:
            attrs: HA state attributes.

        Returns:
            One of ``high`` / ``low`` / ``medium``, or ``None`` when the
            attribute is absent or names nothing Sber documents.
        """
        sensitivity = attrs.get("sensitivity") or attrs.get("motion_sensitivity")
        if sensitivity is None:
            return None
        s = str(sensitivity).lower()
        if s not in FEATURE_ENUM_VALUES["sensor_sensitive"]:
            return None
        return s

    def _build_sber_value_dict(self) -> dict:
        """Build the Sber value dict for the sensor's feature.

        Per Sber C2C specification, ``integer_value`` must be a string.

        Returns:
            Dict with 'type' and the corresponding value field.
        """
        value = self._get_sber_value()
        value_field = self._TYPE_KEY_MAP[self._sber_value_type]
        if self._sber_value_type == "INTEGER":
            value = str(value)
        return {"type": self._sber_value_type, value_field: value}

    def _create_features_list(self) -> list[str]:
        """Return Sber feature list including the sensor's value key.

        Adds ``battery_percentage`` and ``battery_low_power`` if battery
        level is available. Adds ``signal_strength`` if signal data is present.

        Returns:
            List of Sber feature strings supported by this entity.
        """
        features = [*super()._create_features_list(), self._sber_value_key]
        self._append_battery_signal_features(features)
        if self._sensor_sensitive is not None:
            features.append("sensor_sensitive")
        return features

    def _publishes_value_while_offline(self) -> bool:
        """Whether the value key must be emitted even with ``online=false``.

        Sber marks some features obligatory (``✔︎``) for a category —
        ``water_leak_state``, ``doorcontact_state``, ``smoke_state``,
        ``gas_leak_state`` — and drops a device whose publish lacks them
        (:data:`CATEGORY_OBLIGATORY_FEATURES`).  Those keep being sent:
        ``false`` there means "no alarm reported", which is not a
        fabricated measurement.

        Everything else (``temperature``, ``humidity``) is a *reading*,
        and an offline sensor has none — see
        :meth:`_build_current_state`.

        Returns:
            True when the value key is obligatory for this category.
        """
        return self._sber_value_key in CATEGORY_OBLIGATORY_FEATURES.get(self.category, frozenset())

    def _build_current_state(self) -> dict[str, dict]:
        """Build Sber current state payload with online, value, battery, and signal keys.

        The value key is omitted while the sensor is offline unless it is
        obligatory for the category (:meth:`_publishes_value_while_offline`).
        ``_get_sber_value`` falls back to ``0`` when the HA state is
        ``unavailable`` / ``unknown``, and publishing that alongside
        ``online=false`` wrote a fake 0 °C into the Sber history on every
        Zigbee dropout (issue #63).  Sending no key at all leaves the last
        real reading in place, which is what the sensor actually knows.

        Returns:
            Dict mapping entity_id to its Sber state representation.
        """
        states = [make_state(SberFeature.ONLINE, make_bool_value(self._is_online))]
        if self._is_online or self._publishes_value_while_offline():
            states.append({"key": self._sber_value_key, "value": self._build_sber_value_dict()})
        self._append_battery_signal_states(states)
        if self._sensor_sensitive is not None:
            states.append(make_state(SberFeature.SENSOR_SENSITIVE, make_enum_value(self._sensor_sensitive)))
        return {self.entity_id: {"states": states}}
