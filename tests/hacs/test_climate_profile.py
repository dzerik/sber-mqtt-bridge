"""Cross-check climate model, readings and HA service calls."""

import pytest

from custom_components.sber_mqtt_bridge.command_schema import build_command_schema
from custom_components.sber_mqtt_bridge.devices.climate import ClimateEntity
from custom_components.sber_mqtt_bridge.devices.hvac_heater import HvacHeaterEntity
from custom_components.sber_mqtt_bridge.devices.hvac_radiator import HvacRadiatorEntity


def _device(cls=ClimateEntity, mode="cool", **attrs):
    entity = cls({"entity_id": "climate.room", "name": "Room"})
    entity.fill_by_ha_state({"state": mode, "attributes": attrs})
    return entity


def _read(entity):
    readings = entity.to_sber_current_state()["climate.room"]["states"]
    return {item["key"]: item["value"] for item in readings}


def _cmd(entity, key, value):
    packet = {"type": "ENUM", "enum_value": value}
    return entity.process_cmd({"states": [{"key": key, "value": packet}]})


@pytest.mark.parametrize(
    ("cls", "key", "expected"),
    [
        (ClimateEntity, "hvac_work_mode", "auto"),
        (HvacHeaterEntity, "hvac_thermostat_mode", "auto"),
    ],
)
def test_auto_from_heat_cool_round_trips_with_original_spelling(cls, key, expected):
    entity = _device(cls, mode="Heat_Cool", hvac_modes=["OFF", "Heat_Cool"])
    assert entity.create_allowed_values_list()[key]["enum_values"]["values"] == [expected]
    assert _read(entity)[key]["enum_value"] == expected
    assert _cmd(entity, key, expected)[0]["url"]["service_data"] == {"hvac_mode": "Heat_Cool"}


def test_model_never_reports_unavailable_preset_or_swing_mode():
    entity = _device(
        hvac_modes=["cool"], preset_modes=["eco"], preset_mode="boost", swing_modes=["off"], swing_mode="vertical"
    )
    state = _read(entity)
    assert state["hvac_work_mode"]["enum_value"] == "cooling"
    assert "hvac_air_flow_direction" not in state
    assert not _cmd(entity, "hvac_work_mode", "turbo")


def test_removed_controls_are_ignored_by_model_schema_reading_and_command():
    entity = _device(fan_modes=["Low", "High"], fan_mode="Low")
    key = "hvac_air_flow_power"
    entity.removed_features = [key]
    assert key not in entity.get_final_features_list()
    assert key not in entity.create_allowed_values_list()
    assert key not in {item["key"] for item in build_command_schema(entity)}
    assert key not in _read(entity)
    assert not _cmd(entity, key, "high")


def test_setpoint_profile_handles_an_empty_native_grid():
    entity = _device(HvacRadiatorEntity, mode="heat", min_temp=19.5, max_temp=24.5, target_temp_step=1)
    assert "hvac_temp_set" not in entity.get_final_features_list()
    assert "hvac_temp_set" not in _read(entity)
    assert not entity.process_cmd(
        {"states": [{"key": "hvac_temp_set", "value": {"type": "FLOAT", "float_value": 20.5}}]}
    )


def test_ac_registry_step_survives_partial_state_and_rejects_misaligned_commands():
    entity = ClimateEntity(
        {
            "entity_id": "climate.room",
            "name": "Room",
            "capabilities": {"min_temp": 16, "max_temp": 31, "target_temp_step": 2},
        }
    )
    entity.fill_by_ha_state({"state": "OFF", "attributes": {"temperature": 28}})
    assert entity.current_state is False
    assert entity.create_allowed_values_list()["hvac_temp_set"]["integer_values"] == {
        "min": "16",
        "max": "30",
        "step": "2",
    }

    def set_temp(value):
        return entity.process_cmd({"states": [{"key": "hvac_temp_set", "value": {"integer_value": value}}]})

    assert not set_temp(25)
    assert set_temp(26)[0]["url"]["service_data"] == {"temperature": 26}
    assert set_temp(999)[0]["url"]["service_data"] == {"temperature": 30}


def test_preset_without_hvac_modes_keeps_native_service():
    entity = _device(preset_modes=["Eco"], preset_mode="Eco")
    result = _cmd(entity, "hvac_work_mode", "eco")
    assert result[0]["url"]["service_data"] == {"preset_mode": "Eco"}
