"""Sber Light entity — maps HA light to Sber light category.

Supports brightness, color temperature, RGB color (HSV), and light mode.
Uses LinearConverter for value range mapping and ColorConverter for HSV.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from functools import partial
from typing import ClassVar

from salute_c2c_spec.sber_models import make_state_for
from salute_mapper.c2c_light import COLOR_MODES as COLOR_MODES
from salute_mapper.c2c_light import (
    LIGHT_COMMANDS,
    LIGHT_DEPENDENCIES,
    LightSnapshot,
)
from salute_mapper.c2c_light import NON_DIMMABLE_MODES as NON_DIMMABLE_MODES

from .base_entity import SENSOR_LINK_ROLES, AttrSpec, BaseEntity, CommandResult, _safe_int_parser
from .profile import profile_parameters

LIGHT_ENTITY_CATEGORY = "light"
"""Sber device category for light entities."""


class LightEntity(BaseEntity):
    """Sber light entity with brightness, color, and color temperature support.

    Maps HA light entities to the Sber 'light' category with support for:
    - On/off control
    - Brightness (scaled 0-255 HA ↔ 100-900 Sber)
    - Color temperature (mireds ↔ 0-1000 Sber, reversed)
    - RGB color via HSV conversion
    - Light mode (white / colour)

    Accepts battery / battery_low / signal_strength linked sensors via
    :attr:`LINKABLE_ROLES` (Zigbee lights commonly report these).

    Command handlers address the entity in **its own** HA domain
    (:meth:`get_entity_domain`) rather than a hard-coded ``light``, so an
    entity forced into ``light`` / ``led_strip`` by a user type override
    is driven through services that actually exist for it.  For a
    ``light.*`` entity — the only domain these categories map to — the
    emitted calls are unchanged.
    """

    LINKABLE_ROLES = SENSOR_LINK_ROLES

    ATTR_SPECS: ClassVar[tuple[AttrSpec, ...]] = (
        AttrSpec(
            field="supported_features",
            attr_keys=("supported_features",),
            parser=_safe_int_parser,
            default=0,
        ),
        AttrSpec(
            field="supported_color_modes",
            converter=lambda attrs: attrs.get("supported_color_modes"),
            preserve_on_missing=True,
        ),
        AttrSpec(
            field="current_color_mode",
            attr_keys=("color_mode",),
        ),
        AttrSpec(
            field="_ha_brightness_raw",
            attr_keys=("brightness",),
            parser=_safe_int_parser,
        ),
        AttrSpec(
            field="hs_color",
            attr_keys=("hs_color",),
            preserve_on_missing=True,
        ),
        # NOTE: rgb_color / xy_color are intentionally NOT parsed — all
        # colour logic (including LedStripEntity) works exclusively with
        # hs_color, which HA always provides alongside rgb/xy for lights
        # in a colour mode.  Parsing them was dead per-state-change work
        # that falsely implied RGB/XY support.
    )

    def __init__(self, ha_entity_data: dict) -> None:
        """Initialize a lamp without advertising optional controls before discovery."""
        super().__init__(LIGHT_ENTITY_CATEGORY, ha_entity_data)
        self.supported_features: int = 0
        self.supported_color_modes: list[str] = []
        self.current_state = False
        self.current_color_mode: str | None = None
        self._ha_brightness_raw: int | None = None
        self.hs_color: list[float] | None = None
        self._snapshot = LightSnapshot(domain=self.get_entity_domain())
        self.brightness_converter = self._snapshot.brightness_converter
        self.color_temp_converter = self._snapshot.temperature_converter
        self.min_mireds, self.max_mireds = self._snapshot.mireds
        self.current_sber_brightness: int | None = None
        self.current_sber_color_temp: int | None = None

    def fill_by_ha_state(self, ha_state: dict) -> None:
        """Apply HA data while retaining the last useful light readings.

        Args:
            ha_state: Full or partial state supplied by Home Assistant.
        """
        super().fill_by_ha_state(ha_state)
        attrs = ha_state.get("attributes", {})
        # Only a partial off update can omit the lamp's supported modes.
        if ha_state.get("state") != "off":
            self.supported_color_modes = []
        self._apply_attr_specs(attrs)
        self.current_state = ha_state.get("state") == "on"
        self._snapshot = self._snapshot.observe(
            is_on=self.current_state,
            modes=self.supported_color_modes,
            color_mode=self.current_color_mode,
            brightness=self._ha_brightness_raw,
            hs=self.hs_color,
            kelvin=_safe_int_parser(attrs.get("color_temp_kelvin")),
            mireds=_safe_int_parser(attrs.get("color_temp")),
            kelvin_limits=(
                _safe_int_parser(attrs.get("min_color_temp_kelvin")),
                _safe_int_parser(attrs.get("max_color_temp_kelvin")),
            ),
            mired_limits=(_safe_int_parser(attrs.get("min_mireds")), _safe_int_parser(attrs.get("max_mireds"))),
        )
        self.min_mireds, self.max_mireds = self._snapshot.mireds
        self.color_temp_converter = self._snapshot.temperature_converter
        self.current_sber_color_temp = self._snapshot.temperature
        self.current_sber_brightness = self._snapshot.profile().read().get("light_brightness")

    def _create_features_list(self) -> list[str]:
        return [*super()._create_features_list(), *self._snapshot.profile().describe()]

    def create_allowed_values_list(self) -> dict[str, dict]:
        """Return slider limits and mode options for the final model."""
        return profile_parameters(self._snapshot.profile(self.extra_features), self.get_final_features_list())

    def create_dependencies(self) -> dict[str, dict]:
        """Bind colour to the colour mode when both are exposed."""
        keys = self.get_final_features_list()
        return {
            key: {"key": parent, "values": [{"type": "ENUM", "enum_value": mode}]}
            for key, parent, mode in LIGHT_DEPENDENCIES
            if key in keys and parent in keys
        }

    def _build_current_state(self) -> dict[str, dict]:
        states = [make_state_for("online", self._is_online)]
        readings = self._snapshot.profile(self.extra_features).read(report=True)
        # Keep the base entity's once-per-key diagnostic for stray HA readings.
        if self._ha_brightness_raw is not None and "light_brightness" not in readings:
            self._log_undeclared("light_brightness", self.entity_id)
        states.extend(make_state_for(key, value) for key, value in readings.items())
        return {self.entity_id: {"states": states}}

    @property
    def _cmd_handlers(self) -> dict[str, Callable[[dict], list[CommandResult]]]:
        return {key: partial(self._command, key) for key in LIGHT_COMMANDS if key not in self.removed_features}

    def _command(self, key: str, packet: dict) -> list[CommandResult]:
        value: object
        snapshot = self._snapshot
        if key == "on_off":
            if packet.get("type") != "BOOL":
                return []
            value = packet.get("bool_value", False)
        elif key == "light_colour":
            hsv = packet.get("colour_value")
            if hsv is None:
                hsv = {}
            if not isinstance(hsv, dict):
                return []
            value = tuple(hsv.get(channel, 0) for channel in ("h", "s", "v"))
        elif key == "light_mode":
            value = packet.get("enum_value")
            if value == "colour":
                hs = self.hs_color
                pair = (hs[0], hs[1]) if isinstance(hs, (list, tuple)) and len(hs) >= 2 else None
                snapshot = replace(snapshot, hs=pair)
        else:
            value = _safe_int_parser(packet.get("integer_value"))
        call = snapshot.profile(self.extra_features).action(key, value)
        if call is None:
            call = snapshot.direct_action(key, value)
        if call is None:
            if key == "light_mode" and value in ("white", "colour"):
                return [{"update_state": True}]
            return []
        return [self._build_service_call(call.domain, call.service, self.entity_id, call.data or None)]
