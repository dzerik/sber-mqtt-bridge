"""Tests for LightEntity — Sber light device mapping."""

import unittest

from custom_components.sber_mqtt_bridge.devices.led_strip import LedStripEntity
from custom_components.sber_mqtt_bridge.devices.light import LightEntity


def _make_ha_state(
    state="on",
    brightness=200,
    color_temp=300,
    min_mireds=153,
    max_mireds=500,
    supported_color_modes=None,
    color_mode="color_temp",
    hs_color=None,
    rgb_color=None,
    xy_color=None,
    supported_features=0,
):
    """Build a mock HA state dict for light.room."""
    if supported_color_modes is None:
        supported_color_modes = ["color_temp", "xy"]
    return {
        "entity_id": "light.room",
        "state": state,
        "attributes": {
            "brightness": brightness,
            "color_temp": color_temp,
            "min_mireds": min_mireds,
            "max_mireds": max_mireds,
            "supported_color_modes": supported_color_modes,
            "color_mode": color_mode,
            "supported_features": supported_features,
            "hs_color": hs_color if hs_color is not None else [30, 80],
            "rgb_color": rgb_color if rgb_color is not None else [255, 200, 50],
            "xy_color": xy_color if xy_color is not None else [0.5, 0.3],
        },
    }


ENTITY_DATA = {"entity_id": "light.room", "name": "Room Light"}


class TestLightEntityInit(unittest.TestCase):
    """Test LightEntity initialization."""

    def test_init_defaults(self):
        """Entity initializes with correct category and defaults."""
        entity = LightEntity(ENTITY_DATA)
        self.assertEqual(entity.category, "light")
        self.assertEqual(entity.entity_id, "light.room")
        self.assertEqual(entity.name, "Room Light")
        self.assertFalse(entity.current_state)
        self.assertEqual(entity.supported_color_modes, [])


class TestLightFillByHaState(unittest.TestCase):
    """Test fill_by_ha_state parses HA attributes correctly."""

    def test_fill_basic_attributes(self):
        """Brightness, color temp, mireds, and color mode are parsed."""
        entity = LightEntity(ENTITY_DATA)
        ha_state = _make_ha_state()
        entity.fill_by_ha_state(ha_state)

        self.assertTrue(entity.current_state)
        self.assertEqual(entity.min_mireds, 153)
        self.assertEqual(entity.max_mireds, 500)
        self.assertEqual(entity.current_color_mode, "color_temp")
        self.assertEqual(entity.supported_color_modes, ["color_temp", "xy"])
        self.assertIsNotNone(entity.current_sber_brightness)
        self.assertIsNotNone(entity.current_sber_color_temp)

    def test_fill_off_state(self):
        """State 'off' sets current_state to False."""
        entity = LightEntity(ENTITY_DATA)
        entity.fill_by_ha_state(_make_ha_state(state="off"))
        self.assertFalse(entity.current_state)

    def test_fill_none_color_temp(self):
        """None color_temp sets sber_color_temp to None."""
        entity = LightEntity(ENTITY_DATA)
        entity.fill_by_ha_state(_make_ha_state(color_temp=None))
        self.assertIsNone(entity.current_sber_color_temp)

    def test_rgb_xy_attrs_ignored_hs_drives_colour(self):
        """rgb_color/xy_color HA attrs are ignored; colour comes from hs_color only."""
        entity = LightEntity(ENTITY_DATA)
        entity.fill_by_ha_state(
            _make_ha_state(
                color_mode="xy",
                hs_color=[120, 50],
                rgb_color=[10, 20, 30],
                xy_color=[0.4, 0.5],
            )
        )
        # No dead parsed fields left behind.
        self.assertFalse(hasattr(entity, "rgb_color"))
        self.assertFalse(hasattr(entity, "xy_color"))
        # Colour state on the wire is derived from hs_color.
        states = entity.to_sber_current_state()["light.room"]["states"]
        colour = next(s for s in states if s["key"] == "light_colour")
        self.assertEqual(colour["value"]["colour_value"]["h"], 120)

    def test_fill_updates_mireds_limits(self):
        """color_temp_converter limits are updated from mireds."""
        entity = LightEntity(ENTITY_DATA)
        entity.fill_by_ha_state(_make_ha_state(min_mireds=100, max_mireds=400))
        self.assertEqual(entity.color_temp_converter.ha_side_min, 100)
        self.assertEqual(entity.color_temp_converter.ha_side_max, 400)


class TestLightCreateFeaturesList(unittest.TestCase):
    """Test create_features_list returns correct features based on color modes."""

    def test_features_xy_and_color_temp(self):
        """Both xy and color_temp modes produce full feature list."""
        entity = LightEntity(ENTITY_DATA)
        entity.fill_by_ha_state(_make_ha_state(supported_color_modes=["color_temp", "xy"]))
        features = entity.get_final_features_list()
        self.assertIn("on_off", features)
        self.assertIn("light_colour", features)
        self.assertIn("light_mode", features)
        self.assertIn("light_brightness", features)
        self.assertIn("light_colour_temp", features)
        self.assertIn("online", features)

    def test_features_only_color_temp(self):
        """Only color_temp mode omits xy-related features."""
        entity = LightEntity(ENTITY_DATA)
        entity.fill_by_ha_state(_make_ha_state(supported_color_modes=["color_temp"]))
        features = entity.get_final_features_list()
        self.assertIn("on_off", features)
        self.assertIn("light_colour_temp", features)
        self.assertNotIn("light_colour", features)
        self.assertNotIn("light_mode", features)

    def test_features_only_xy(self):
        """Only xy mode omits color_temp feature."""
        entity = LightEntity(ENTITY_DATA)
        entity.fill_by_ha_state(_make_ha_state(supported_color_modes=["xy"]))
        features = entity.get_final_features_list()
        self.assertIn("light_colour", features)
        self.assertNotIn("light_colour_temp", features)

    def test_features_no_modes(self):
        """No color modes means only on_off and online."""
        entity = LightEntity(ENTITY_DATA)
        entity.fill_by_ha_state(_make_ha_state(supported_color_modes=[]))
        features = entity.get_final_features_list()
        self.assertIn("on_off", features)
        self.assertNotIn("light_colour", features)
        self.assertNotIn("light_colour_temp", features)


class TestLightToSberCurrentState(unittest.TestCase):
    """Test to_sber_current_state builds correct Sber state payload."""

    def test_on_state_color_temp_mode(self):
        """On state in color_temp mode includes on_off, brightness, light_colour_temp, light_mode=white."""
        entity = LightEntity(ENTITY_DATA)
        entity.fill_by_ha_state(_make_ha_state(state="on", color_mode="color_temp", brightness=200, color_temp=300))
        result = entity.to_sber_current_state()
        self.assertIn("light.room", result)
        states = result["light.room"]["states"]
        keys = [s["key"] for s in states]

        self.assertIn("on_off", keys)
        on_off = next(s for s in states if s["key"] == "on_off")
        self.assertTrue(on_off["value"]["bool_value"])

        self.assertIn("light_brightness", keys)
        self.assertIn("light_colour_temp", keys)
        self.assertIn("light_mode", keys)
        mode = next(s for s in states if s["key"] == "light_mode")
        self.assertEqual(mode["value"]["enum_value"], "white")

    def test_on_state_xy_mode(self):
        """On state in xy mode includes light_colour and light_mode=colour."""
        entity = LightEntity(ENTITY_DATA)
        entity.fill_by_ha_state(_make_ha_state(state="on", color_mode="xy", hs_color=[30, 80], brightness=200))
        result = entity.to_sber_current_state()
        states = result["light.room"]["states"]
        keys = [s["key"] for s in states]

        self.assertIn("light_colour", keys)
        colour = next(s for s in states if s["key"] == "light_colour")
        self.assertIn("h", colour["value"]["colour_value"])
        self.assertIn("s", colour["value"]["colour_value"])
        self.assertIn("v", colour["value"]["colour_value"])

        mode = next(s for s in states if s["key"] == "light_mode")
        self.assertEqual(mode["value"]["enum_value"], "colour")

    def test_off_state(self):
        """В состоянии OFF публикуются все заявленные функции лампы.

        Раньше выключенная лампа отдавала только on_off и яркость.  Тем же
        payload мост отвечает на ``down/status_request``, а Sber требует,
        чтобы в ответе присутствовали все заявленные функции устройства.
        Если тест упадёт — выключенная лампа снова начнёт отвечать Сберу
        обрезанным состоянием, и приложение покажет её режим/цвет пустыми.
        """
        entity = LightEntity(ENTITY_DATA)
        entity.fill_by_ha_state(_make_ha_state(state="on", brightness=200))
        entity.fill_by_ha_state(_make_ha_state(state="off", brightness=100))
        result = entity.to_sber_current_state()
        states = result["light.room"]["states"]
        keys = [s["key"] for s in states]

        on_off = next(s for s in states if s["key"] == "on_off")
        self.assertFalse(on_off["value"]["bool_value"])
        self.assertIn("light_mode", keys)
        self.assertIn("light_colour", keys)
        self.assertIn("light_colour_temp", keys)

    def test_unknown_brightness_is_omitted_until_observed(self):
        """A bridge starting with the light off must not report a made-up brightness."""
        entity = LightEntity(ENTITY_DATA)
        entity.fill_by_ha_state(_make_ha_state(state="off", brightness=None))
        states = {s["key"]: s["value"] for s in entity.to_sber_current_state()["light.room"]["states"]}
        assert states["on_off"]["bool_value"] is False
        assert "light_brightness" not in states

    def test_off_updates_keep_last_reported_brightness(self):
        """A null or absent brightness keeps the last reading across off and on."""
        entity = LightEntity(ENTITY_DATA)
        missing = _make_ha_state(state="off")
        del missing["attributes"]["brightness"]
        for ha_state, expected in (
            (_make_ha_state(brightness=138), "533"),
            (_make_ha_state(state="off", brightness=None), "533"),
            (missing, "533"),
            (_make_ha_state(brightness=255), "900"),
            (_make_ha_state(brightness=0), "100"),
            (missing, "100"),
        ):
            with self.subTest(state=ha_state, expected=expected):
                entity.fill_by_ha_state(ha_state)
                states = {s["key"]: s["value"] for s in entity.to_sber_current_state()["light.room"]["states"]}
                assert states["on_off"]["bool_value"] == (ha_state["state"] == "on")
                assert states["light_brightness"]["integer_value"] == expected


class TestLightProcessCmd(unittest.TestCase):
    """Test process_cmd dispatches HA service calls correctly."""

    def _make_entity(self, state="on", brightness=200):
        entity = LightEntity(ENTITY_DATA)
        entity.fill_by_ha_state(_make_ha_state(state=state, brightness=brightness))
        return entity

    def test_cmd_on_off_turn_on(self):
        """on_off=True generates light.turn_on service call."""
        entity = self._make_entity(state="off")
        result = entity.process_cmd({"states": [{"key": "on_off", "value": {"type": "BOOL", "bool_value": True}}]})
        self.assertEqual(len(result), 1)
        url = result[0]["url"]
        self.assertEqual(url["domain"], "light")
        self.assertEqual(url["service"], "turn_on")
        self.assertEqual(url["target"]["entity_id"], "light.room")

    def test_cmd_on_off_turn_off(self):
        """on_off=False generates light.turn_off service call."""
        entity = self._make_entity()
        result = entity.process_cmd({"states": [{"key": "on_off", "value": {"type": "BOOL", "bool_value": False}}]})
        url = result[0]["url"]
        self.assertEqual(url["service"], "turn_off")

    def test_cmd_brightness_when_on(self):
        """light_brightness while on generates turn_on with brightness."""
        entity = self._make_entity(state="on")
        result = entity.process_cmd(
            {"states": [{"key": "light_brightness", "value": {"type": "INTEGER", "integer_value": 500}}]}
        )
        self.assertEqual(len(result), 1)
        url = result[0]["url"]
        self.assertEqual(url["service"], "turn_on")
        self.assertIn("brightness", url["service_data"])
        br = url["service_data"]["brightness"]
        self.assertGreaterEqual(br, 50)
        self.assertLessEqual(br, 255)

    def test_cmd_brightness_when_off_still_sends(self):
        """light_brightness while off still generates service call (state not gated)."""
        entity = self._make_entity(state="off")
        result = entity.process_cmd(
            {"states": [{"key": "light_brightness", "value": {"type": "INTEGER", "integer_value": 500}}]}
        )
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["url"]["service"], "turn_on")

    def test_cmd_light_colour_when_on(self):
        """light_colour with HSV generates turn_on with hs_color."""
        entity = self._make_entity(state="on")
        result = entity.process_cmd(
            {
                "states": [
                    {"key": "light_colour", "value": {"type": "COLOUR", "colour_value": {"h": 120, "s": 500, "v": 500}}}
                ]
            }
        )
        self.assertEqual(len(result), 1)
        url = result[0]["url"]
        self.assertEqual(url["service"], "turn_on")
        self.assertIn("hs_color", url["service_data"])
        self.assertIn("brightness", url["service_data"])

    def test_cmd_light_colour_when_off_still_sends(self):
        """light_colour while off still generates service call (state not gated)."""
        entity = self._make_entity(state="off")
        result = entity.process_cmd(
            {
                "states": [
                    {"key": "light_colour", "value": {"type": "COLOUR", "colour_value": {"h": 120, "s": 500, "v": 500}}}
                ]
            }
        )
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["url"]["service"], "turn_on")

    def test_cmd_light_colour_none_value(self):
        """light_colour with no colour_value uses default."""
        entity = self._make_entity(state="on")
        result = entity.process_cmd({"states": [{"key": "light_colour", "value": {"type": "COLOUR"}}]})
        self.assertEqual(len(result), 1)

    def test_cmd_light_mode_colour_no_hs(self):
        """light_mode=colour without hs_color returns update_state fallback."""
        entity = self._make_entity()
        entity.hs_color = None  # Clear hs_color to test fallback
        result = entity.process_cmd(
            {"states": [{"key": "light_mode", "value": {"type": "ENUM", "enum_value": "colour"}}]}
        )
        self.assertEqual(len(result), 1)
        self.assertIn("update_state", result[0])
        # current_color_mode is NOT mutated in process_cmd — it will be
        # updated by fill_by_ha_state when HA confirms the state change.

    def test_cmd_light_mode_colour_with_hs(self):
        """light_mode=colour with hs_color sends turn_on with hs_color."""
        entity = self._make_entity()
        entity.hs_color = [120.0, 80.0]
        result = entity.process_cmd(
            {"states": [{"key": "light_mode", "value": {"type": "ENUM", "enum_value": "colour"}}]}
        )
        self.assertEqual(len(result), 1)
        url = result[0]["url"]
        self.assertEqual(url["service"], "turn_on")
        self.assertEqual(url["service_data"]["hs_color"], [120.0, 80.0])
        # current_color_mode is NOT mutated in process_cmd — deferred to fill_by_ha_state

    def test_cmd_light_mode_white(self):
        """light_mode=white sends turn_on with color_temp to switch HA mode."""
        entity = self._make_entity()
        result = entity.process_cmd(
            {"states": [{"key": "light_mode", "value": {"type": "ENUM", "enum_value": "white"}}]}
        )
        self.assertEqual(entity.current_color_mode, "color_temp")
        url = result[0]["url"]
        self.assertEqual(url["service"], "turn_on")
        self.assertIn("color_temp_kelvin", url["service_data"])

    def test_cmd_light_colour_temp_when_on(self):
        """light_colour_temp generates turn_on with color_temp."""
        entity = self._make_entity(state="on")
        result = entity.process_cmd(
            {"states": [{"key": "light_colour_temp", "value": {"type": "INTEGER", "integer_value": 500}}]}
        )
        self.assertEqual(len(result), 1)
        url = result[0]["url"]
        self.assertEqual(url["service"], "turn_on")
        self.assertIn("color_temp_kelvin", url["service_data"])

    def test_cmd_light_colour_temp_when_off_still_sends(self):
        """light_colour_temp while off still generates service call (state not gated)."""
        entity = self._make_entity(state="off")
        result = entity.process_cmd(
            {"states": [{"key": "light_colour_temp", "value": {"type": "INTEGER", "integer_value": 500}}]}
        )
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["url"]["service"], "turn_on")

    def test_cmd_empty_dict(self):
        """Empty dict (no 'states' key) returns empty list."""
        entity = self._make_entity()
        result = entity.process_cmd({})
        self.assertEqual(result, [])

    def test_cmd_empty_states(self):
        """Empty states list returns empty result."""
        entity = self._make_entity()
        result = entity.process_cmd({"states": []})
        self.assertEqual(result, [])

    def test_cmd_multiple_commands(self):
        """Обе команды из одного payload доезжают до HA.

        `on_off: true` и `light_brightness` дают один и тот же вызов
        `light.turn_on`, поэтому `BaseEntity.process_cmd` сливает их в
        ОДИН вызов с объединённым `service_data`. Если тест упадёт —
        значит либо потерялась яркость, либо лампа сначала зажглась на
        старой яркости и только потом переехала на новую (видимый
        пользователю скачок), либо слияние вернуло вызов не того сервиса.
        """
        entity = self._make_entity(state="on")
        result = entity.process_cmd(
            {
                "states": [
                    {"key": "on_off", "value": {"type": "BOOL", "bool_value": True}},
                    {"key": "light_brightness", "value": {"type": "INTEGER", "integer_value": 700}},
                ]
            }
        )
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["url"]["service"], "turn_on")
        self.assertIn("brightness", result[0]["url"]["service_data"])


class TestLightProcessStateChange(unittest.TestCase):
    """Test process_state_change updates internal state."""

    def test_state_change_updates(self):
        """process_state_change calls fill_by_ha_state with new state."""
        entity = LightEntity(ENTITY_DATA)
        old = _make_ha_state(state="off")
        new = _make_ha_state(state="on", brightness=255)
        entity.fill_by_ha_state(old)
        self.assertFalse(entity.current_state)
        entity.process_state_change(old, new)
        self.assertTrue(entity.current_state)


class TestLightAllowedValues(unittest.TestCase):
    """Test create_allowed_values_list."""

    def test_allowed_values_xy_and_color_temp(self):
        """Both modes produce brightness, mode, and colour_temp limits."""
        entity = LightEntity(ENTITY_DATA)
        entity.fill_by_ha_state(_make_ha_state(supported_color_modes=["color_temp", "xy"]))
        av = entity.create_allowed_values_list()
        self.assertIn("light_brightness", av)
        self.assertIn("light_mode", av)
        self.assertIn("light_colour_temp", av)
        self.assertEqual(av["light_brightness"]["type"], "INTEGER")
        self.assertEqual(av["light_mode"]["type"], "ENUM")

    def test_allowed_values_never_describe_the_colour_feature(self):
        """У ``light_colour`` записи в ``allowed_values`` быть не должно.

        Что сломается у пользователя, если тест упадёт: Sber разрешает
        ``allowed_values`` только для FLOAT / INTEGER / ENUM
        (c2c/allowed_values), поэтому описание цветовой функции делает
        модель невалидной — облако вправе отвергнуть её целиком, и лампа
        просто не появится в приложении, молча.
        """
        entity = LightEntity(ENTITY_DATA)
        entity.fill_by_ha_state(_make_ha_state(supported_color_modes=["color_temp", "xy"]))
        self.assertIn("light_colour", entity.get_final_features_list())
        self.assertNotIn("light_colour", entity.create_allowed_values_list())

    def test_allowed_values_empty_modes(self):
        """No color modes produce empty allowed values."""
        entity = LightEntity(ENTITY_DATA)
        entity.fill_by_ha_state(_make_ha_state(supported_color_modes=[]))
        av = entity.create_allowed_values_list()
        self.assertEqual(av, {})

    def test_allowed_values_color_temp_only_includes_brightness(self):
        """CCT-only lamp gets brightness limits alongside colour_temp (issue #44)."""
        entity = LightEntity(ENTITY_DATA)
        entity.fill_by_ha_state(_make_ha_state(supported_color_modes=["color_temp"]))
        av = entity.create_allowed_values_list()
        self.assertIn("light_brightness", av)
        self.assertEqual(av["light_brightness"]["integer_values"], {"min": "100", "max": "900", "step": "1"})
        self.assertIn("light_colour_temp", av)

    def test_allowed_values_cover_extra_features(self):
        """A feature added via extra_features gets its allowed values (issue #44).

        Without limits Sber renders a dead slider — allowed_values must be
        built from the final features list, not from capability heuristics.
        """
        entity = LightEntity(ENTITY_DATA)
        entity.fill_by_ha_state(_make_ha_state(supported_color_modes=[]))
        entity.extra_features = ["light_brightness"]
        av = entity.create_allowed_values_list()
        self.assertIn("light_brightness", av)
        self.assertEqual(av["light_brightness"]["type"], "INTEGER")

    def test_allowed_values_respect_removed_features(self):
        """A feature removed via removed_features loses its allowed values."""
        entity = LightEntity(ENTITY_DATA)
        entity.fill_by_ha_state(_make_ha_state(supported_color_modes=["color_temp", "xy"]))
        entity.removed_features = ["light_brightness"]
        av = entity.create_allowed_values_list()
        self.assertNotIn("light_brightness", av)
        self.assertIn("light_mode", av)


class TestKelvinAttributes(unittest.TestCase):
    """Modern HA publishes only *_kelvin color-temp attributes (no mireds).

    HA ≥2026 dropped ``color_temp`` / ``min_mireds`` / ``max_mireds`` from
    light state attributes — the bridge must read ``color_temp_kelvin`` /
    ``min_color_temp_kelvin`` / ``max_color_temp_kelvin`` (audit of #44).
    """

    def _kelvin_state(self, kelvin=3000, min_kelvin=2000, max_kelvin=6500):
        return {
            "entity_id": "light.room",
            "state": "on",
            "attributes": {
                "brightness": 200,
                "color_temp_kelvin": kelvin,
                "min_color_temp_kelvin": min_kelvin,
                "max_color_temp_kelvin": max_kelvin,
                "supported_color_modes": ["color_temp"],
                "color_mode": "color_temp",
            },
        }

    def test_kelvin_only_state_parses_color_temp(self):
        """Without mireds attrs, color temp state is still parsed."""
        entity = LightEntity(ENTITY_DATA)
        entity.fill_by_ha_state(self._kelvin_state())
        self.assertIsNotNone(entity.current_sber_color_temp)

    def test_kelvin_limits_update_converter(self):
        """Kelvin limits are converted to mireds for the converter.

        min_kelvin=2000 → max_mireds=500; max_kelvin=6500 → min_mireds≈154.
        """
        entity = LightEntity(ENTITY_DATA)
        entity.fill_by_ha_state(self._kelvin_state(min_kelvin=2000, max_kelvin=6500))
        self.assertEqual(entity.color_temp_converter.ha_side_max, 500)
        self.assertEqual(entity.color_temp_converter.ha_side_min, 154)

    def test_kelvin_edges_map_to_sber_scale_edges(self):
        """Coldest kelvin → sber 1000, warmest kelvin → sber 0 (reversed)."""
        entity = LightEntity(ENTITY_DATA)
        entity.fill_by_ha_state(self._kelvin_state(kelvin=6500))
        self.assertEqual(entity.current_sber_color_temp, 1000)
        entity.fill_by_ha_state(self._kelvin_state(kelvin=2000))
        self.assertEqual(entity.current_sber_color_temp, 0)

    def test_mireds_fallback_still_works(self):
        """Legacy HA with mireds-only attributes keeps working."""
        entity = LightEntity(ENTITY_DATA)
        entity.fill_by_ha_state(_make_ha_state(color_temp=300, min_mireds=153, max_mireds=500))
        self.assertIsNotNone(entity.current_sber_color_temp)
        self.assertEqual(entity.color_temp_converter.ha_side_min, 153)
        self.assertEqual(entity.color_temp_converter.ha_side_max, 500)

    def test_kelvin_preferred_over_mireds(self):
        """When both present, kelvin wins (mireds are stale in modern HA)."""
        entity = LightEntity(ENTITY_DATA)
        state = self._kelvin_state(kelvin=2000)
        state["attributes"]["color_temp"] = 153  # contradicts kelvin: says coldest
        entity.fill_by_ha_state(state)
        # kelvin=2000 == warmest => sber 0, mireds value must be ignored
        self.assertEqual(entity.current_sber_color_temp, 0)

    def test_no_color_temp_attrs_leaves_none(self):
        """Absent color-temp attributes yield None state (feature off)."""
        entity = LightEntity(ENTITY_DATA)
        entity.fill_by_ha_state(
            {
                "entity_id": "light.room",
                "state": "on",
                "attributes": {"supported_color_modes": ["color_temp"], "brightness": 100},
            }
        )
        self.assertIsNone(entity.current_sber_color_temp)


class TestColorTempOnlyBrightness(unittest.TestCase):
    """CCT-only lamps support brightness in HA — feature list must include it (issue #44)."""

    def test_features_color_temp_only_includes_brightness(self):
        """supported_color_modes=["color_temp"] implies brightness support in HA."""
        entity = LightEntity(ENTITY_DATA)
        entity.fill_by_ha_state(_make_ha_state(supported_color_modes=["color_temp"]))
        features = entity.get_final_features_list()
        self.assertIn("light_brightness", features)
        self.assertIn("light_colour_temp", features)

    def test_features_white_mode_includes_brightness(self):
        """supported_color_modes=["white"] implies brightness support in HA."""
        entity = LightEntity(ENTITY_DATA)
        entity.fill_by_ha_state(_make_ha_state(supported_color_modes=["white"]))
        features = entity.get_final_features_list()
        self.assertIn("light_brightness", features)

    def test_features_onoff_mode_no_brightness(self):
        """supported_color_modes=["onoff"] does NOT imply brightness."""
        entity = LightEntity(ENTITY_DATA)
        entity.fill_by_ha_state(_make_ha_state(supported_color_modes=["onoff"]))
        features = entity.get_final_features_list()
        self.assertNotIn("light_brightness", features)


class TestWhiteModeHandling(unittest.TestCase):
    """Regression tests for issue #35 — WLED RGB-only white-mode fix."""

    def _make_rgb_entity(self):
        """Build an RGB-only LightEntity (no CCT, no white channel)."""
        entity = LightEntity(ENTITY_DATA)
        entity.fill_by_ha_state(
            _make_ha_state(
                supported_color_modes=["rgb"],
                color_mode="rgb",
                color_temp=None,
                hs_color=[30.0, 80.0],
            )
        )
        return entity

    def _make_cct_entity(self):
        """Build a CCT-capable LightEntity (color_temp in supported modes)."""
        entity = LightEntity(ENTITY_DATA)
        entity.fill_by_ha_state(
            _make_ha_state(
                supported_color_modes=["color_temp", "hs"],
                color_mode="color_temp",
                color_temp=300,
            )
        )
        return entity

    def _make_rgbw_entity(self):
        """Build a RGBW LightEntity (dedicated white channel)."""
        entity = LightEntity(ENTITY_DATA)
        entity.fill_by_ha_state(
            _make_ha_state(
                supported_color_modes=["rgbw"],
                color_mode="rgbw",
                color_temp=None,
                hs_color=[120.0, 50.0],
            )
        )
        return entity

    def test_rgb_only_light_has_light_mode(self):
        """RGB-only light must have light_mode in features and allowed_values.

        light_mode is required for all colour-capable lights because Sber
        caches the device model and the light_colour feature has a
        light_colour → light_mode=colour dependency in that model.
        """
        entity = self._make_rgb_entity()
        features = entity.get_final_features_list()
        self.assertIn("light_mode", features)
        av = entity.create_allowed_values_list()
        self.assertIn("light_mode", av)
        # Colour and brightness must also be present
        self.assertIn("light_colour", features)
        self.assertIn("light_brightness", features)

    def test_cct_light_has_light_mode(self):
        """Light with color_temp in supported_color_modes must have light_mode."""
        entity = self._make_cct_entity()
        features = entity.get_final_features_list()
        self.assertIn("light_mode", features)
        av = entity.create_allowed_values_list()
        self.assertIn("light_mode", av)

    def test_rgbw_light_has_light_mode(self):
        """Light with rgbw mode (white channel) must have light_mode."""
        entity = self._make_rgbw_entity()
        features = entity.get_final_features_list()
        self.assertIn("light_mode", features)
        av = entity.create_allowed_values_list()
        self.assertIn("light_mode", av)

    def test_cmd_mode_white_on_rgb_only_sets_desaturated_rgb(self):
        """RGB-only light: light_mode:white must produce hs_color=[0,0], NOT color_temp_kelvin."""
        entity = self._make_rgb_entity()
        result = entity.process_cmd(
            {"states": [{"key": "light_mode", "value": {"type": "ENUM", "enum_value": "white"}}]}
        )
        self.assertEqual(len(result), 1)
        url = result[0]["url"]
        self.assertEqual(url["service"], "turn_on")
        self.assertIn("hs_color", url["service_data"])
        self.assertEqual(url["service_data"]["hs_color"], [0, 0])
        self.assertNotIn("color_temp_kelvin", url["service_data"])

    def test_cmd_mode_white_on_cct_uses_color_temp(self):
        """CCT light: light_mode:white must produce color_temp_kelvin, NOT hs_color."""
        entity = self._make_cct_entity()
        result = entity.process_cmd(
            {"states": [{"key": "light_mode", "value": {"type": "ENUM", "enum_value": "white"}}]}
        )
        self.assertEqual(len(result), 1)
        url = result[0]["url"]
        self.assertEqual(url["service"], "turn_on")
        self.assertIn("color_temp_kelvin", url["service_data"])
        self.assertNotIn("hs_color", url["service_data"])


class TestLightIssue63(unittest.TestCase):
    """Регрессии issue #63: белый режим, нижний край яркости, полнота состояния."""

    def _make_two_mode_entity(self, color_mode="hs"):
        """Двухрежимная лампа (CCT + цвет) в заданном текущем режиме HA."""
        entity = LightEntity(ENTITY_DATA)
        entity.fill_by_ha_state(
            _make_ha_state(
                state="on",
                supported_color_modes=["color_temp", "hs"],
                color_mode=color_mode,
                # HA обнуляет color_temp у лампы, находящейся в цветном режиме
                color_temp=300 if color_mode == "color_temp" else None,
                hs_color=[30.0, 80.0],
            )
        )
        return entity

    def test_cmd_mode_white_on_two_mode_lamp_in_colour_mode(self):
        """Двухрежимная лампа в цветном режиме по команде «белый» уходит в CCT.

        HA обнуляет ``color_temp_kelvin``, пока лампа в цветном режиме, и
        старое условие проверяло именно текущее значение — команда падала
        в ветку «лампа только RGB» и присылала обесцвеченный ЦВЕТ
        (``hs_color=[0, 0]``).  Если тест упадёт — кнопка «белый» в
        приложении Сбера снова перестанет включать настоящий белый.
        """
        entity = self._make_two_mode_entity(color_mode="hs")
        result = entity.process_cmd(
            {"states": [{"key": "light_mode", "value": {"type": "ENUM", "enum_value": "white"}}]}
        )
        self.assertEqual(len(result), 1)
        service_data = result[0]["url"]["service_data"]
        self.assertIn("color_temp_kelvin", service_data)
        self.assertNotIn("hs_color", service_data)

    def test_cmd_mode_white_restores_last_known_colour_temp(self):
        """«Белый» возвращает лампу к последней известной цветовой температуре.

        Пользователь ушёл в цвет и вернулся — ожидается тот же белый, что
        был до этого, а не произвольный.  Если тест упадёт, лампа при
        каждом возврате в белый будет прыгать на другую температуру.
        """
        entity = self._make_two_mode_entity(color_mode="color_temp")
        expected_kelvin = entity.process_cmd(
            {"states": [{"key": "light_mode", "value": {"type": "ENUM", "enum_value": "white"}}]}
        )[0]["url"]["service_data"]["color_temp_kelvin"]

        # Лампа переходит в цветной режим — HA перестаёт отдавать CCT
        entity.fill_by_ha_state(
            _make_ha_state(
                state="on",
                supported_color_modes=["color_temp", "hs"],
                color_mode="hs",
                color_temp=None,
                hs_color=[30.0, 80.0],
            )
        )
        self.assertIsNone(entity.current_sber_color_temp)

        result = entity.process_cmd(
            {"states": [{"key": "light_mode", "value": {"type": "ENUM", "enum_value": "white"}}]}
        )
        self.assertEqual(result[0]["url"]["service_data"]["color_temp_kelvin"], expected_kelvin)

    def test_cmd_mode_white_falls_back_to_mid_range(self):
        """Лампа, ни разу не виденная в белом, получает середину диапазона CCT.

        Осмысленное нейтральное значение вместо провала в RGB-ветку.  Если
        тест упадёт — у только что добавленной лампы «белый» опять станет
        обесцвеченным цветом.
        """
        entity = self._make_two_mode_entity(color_mode="hs")
        self.assertIsNone(entity.current_sber_color_temp)
        service_data = entity.process_cmd(
            {"states": [{"key": "light_mode", "value": {"type": "ENUM", "enum_value": "white"}}]}
        )[0]["url"]["service_data"]
        # Середина шкалы Sber 0..1000 → середина диапазона майредов лампы
        mid_mireds = entity.color_temp_converter.sber_to_ha(500)
        self.assertEqual(service_data["color_temp_kelvin"], int(1_000_000 / mid_mireds))

    def test_cmd_brightness_min_does_not_turn_lamp_off(self):
        """Нижнее положение слайдера яркости Сбера не гасит лампу.

        В HA ``brightness: 0`` означает «выключить», а минимум Sber (100)
        конвертируется ровно в 0.  Лампа гасла, мост публиковал
        ``light_brightness: 100``, слайдер вставал вниз — и следующее
        касание гасило её снова.  Если тест упадёт, цикл вернётся.
        """
        entity = self._make_two_mode_entity()
        for sber_value in (100, 101, 102):
            with self.subTest(sber_value=sber_value):
                result = entity.process_cmd(
                    {
                        "states": [
                            {"key": "light_brightness", "value": {"type": "INTEGER", "integer_value": str(sber_value)}}
                        ]
                    }
                )
                self.assertGreaterEqual(result[0]["url"]["service_data"]["brightness"], 1)

    def test_state_carries_both_colour_channels_in_colour_mode(self):
        """В цветном режиме публикуются и light_colour, и light_colour_temp.

        Тем же payload мост отвечает на ``down/status_request``, где Sber
        требует все заявленные функции.  Если тест упадёт — приложение
        получит неполный ответ и потеряет один из каналов лампы.
        """
        entity = self._make_two_mode_entity(color_mode="color_temp")
        entity.fill_by_ha_state(
            _make_ha_state(
                state="on",
                supported_color_modes=["color_temp", "hs"],
                color_mode="hs",
                color_temp=None,
                hs_color=[120.0, 50.0],
            )
        )
        keys = [s["key"] for s in entity.to_sber_current_state()["light.room"]["states"]]
        self.assertIn("light_colour", keys)
        self.assertIn("light_colour_temp", keys)
        self.assertIn("light_mode", keys)

    def test_cct_only_lamp_never_publishes_light_colour(self):
        """CCT-лампа не начинает публиковать незаявленную функцию light_colour.

        Полнота состояния не должна превращаться в утечку ключей, которых
        нет в модели устройства: Sber показал бы мёртвый цветовой круг
        (история issue #44).  Если тест упадёт — вернётся эта регрессия.
        """
        entity = LightEntity(ENTITY_DATA)
        entity.fill_by_ha_state(
            _make_ha_state(
                state="on",
                supported_color_modes=["color_temp"],
                color_mode="color_temp",
                color_temp=300,
            )
        )
        keys = [s["key"] for s in entity.to_sber_current_state()["light.room"]["states"]]
        self.assertNotIn("light_colour", keys)
        self.assertIn("light_colour_temp", keys)


class TestLedStripInheritsLightFixes(unittest.TestCase):
    """Категория led_strip наследует LightEntity — правки чинят и её."""

    def _make_entity(self):
        """Двухрежимная LED-лента в цветном режиме HA."""
        entity = LedStripEntity({"entity_id": "light.strip", "name": "Strip"})
        entity.fill_by_ha_state(
            _make_ha_state(
                state="on",
                supported_color_modes=["color_temp", "hs"],
                color_mode="hs",
                color_temp=None,
                hs_color=[30.0, 80.0],
            )
        )
        return entity

    def test_category_is_led_strip(self):
        """Категория остаётся led_strip — иначе устройство перерегистрируется у Сбера."""
        self.assertEqual(self._make_entity().category, "led_strip")

    def test_cmd_mode_white_uses_colour_temp(self):
        """У ленты «белый» тоже переводит лампу в CCT, а не в обесцвеченный цвет."""
        service_data = self._make_entity().process_cmd(
            {"states": [{"key": "light_mode", "value": {"type": "ENUM", "enum_value": "white"}}]}
        )[0]["url"]["service_data"]
        self.assertIn("color_temp_kelvin", service_data)
        self.assertNotIn("hs_color", service_data)

    def test_cmd_brightness_min_does_not_turn_strip_off(self):
        """У ленты нижний край слайдера яркости тоже не гасит её."""
        result = self._make_entity().process_cmd(
            {"states": [{"key": "light_brightness", "value": {"type": "INTEGER", "integer_value": "100"}}]}
        )
        self.assertGreaterEqual(result[0]["url"]["service_data"]["brightness"], 1)

    def test_state_carries_both_colour_channels(self):
        """Лента отдаёт оба канала цвета — ответ на status_request полон."""
        keys = [s["key"] for s in self._make_entity().to_sber_current_state()["light.strip"]["states"]]
        self.assertIn("light_colour", keys)
        self.assertIn("light_mode", keys)
