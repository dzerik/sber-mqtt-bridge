"""Light profiles must agree with published models and respect saved overrides."""

import pytest

from custom_components.sber_mqtt_bridge.devices.led_strip import LedStripEntity
from custom_components.sber_mqtt_bridge.devices.light import LightEntity


def send(entity, key, **value):
    return entity.process_cmd({"states": [{"key": key, "value": value}]})


@pytest.mark.parametrize("cls", [LightEntity, LedStripEntity])
def test_removed_controls_are_not_executable(cls):
    lamp = cls({"entity_id": "light.desk", "name": "Desk"})
    lamp.fill_by_ha_state(
        {"state": "on", "attributes": {"supported_color_modes": ["hs", "color_temp"], "brightness": 128}}
    )
    lamp.removed_features = ["light_brightness", "light_colour", "light_mode"]
    assert "light_brightness" not in lamp.create_allowed_values_list()
    assert not lamp.create_dependencies()
    assert not send(lamp, "light_brightness", type="INTEGER", integer_value="500")
    assert not send(lamp, "light_mode", type="ENUM", enum_value="white")
    assert not send(lamp, "light_colour", type="COLOUR", colour_value={"h": 30, "s": 800, "v": 900})


def test_invalid_mode_or_colour_does_not_change_light():
    lamp = LightEntity({"entity_id": "light.desk", "name": "Desk"})
    lamp.fill_by_ha_state({"state": "on", "attributes": {"supported_color_modes": ["hs"]}})
    assert not send(lamp, "light_mode", type="ENUM", enum_value="invalid")
    assert not send(lamp, "light_colour", type="COLOUR", colour_value={"h": "oops", "s": 200, "v": 500})


def test_temperature_range_is_preserved_across_partial_updates():
    lamp = LightEntity({"entity_id": "light.desk", "name": "Desk"})
    lamp.fill_by_ha_state(
        {
            "state": "on",
            "attributes": {
                "supported_color_modes": ["hs", "color_temp"],
                "min_color_temp_kelvin": 3000,
                "max_color_temp_kelvin": 6000,
                "color_temp_kelvin": 3000,
                "brightness": 128,
                "color_mode": "color_temp",
            },
        }
    )
    lamp.fill_by_ha_state({"state": "off", "attributes": {"supported_color_modes": ["hs", "color_temp"]}})
    result = send(lamp, "light_mode", type="ENUM", enum_value="white")
    kelvin = result[0]["url"]["service_data"]["color_temp_kelvin"]
    assert 3000 <= kelvin < 3010


def test_missing_modes_on_power_off_keep_the_model_and_colour():
    lamp = LedStripEntity({"entity_id": "light.desk", "name": "Desk"})
    lamp.fill_by_ha_state(
        {
            "state": "on",
            "attributes": {
                "supported_color_modes": ["hs"],
                "hs_color": [120, 45],
                "color_mode": "hs",
                "brightness": 80,
            },
        }
    )
    declared = lamp.get_final_features_list()
    lamp.fill_by_ha_state({"state": "off", "attributes": {}})
    assert lamp.get_final_features_list() == declared
    result = send(lamp, "light_mode", type="ENUM", enum_value="colour")
    assert result[0]["url"]["service_data"] == {"hs_color": [120, 45]}
    lamp.fill_by_ha_state({"state": "on", "attributes": {"supported_color_modes": ["onoff"]}})
    assert "light_colour" not in lamp.get_final_features_list()
