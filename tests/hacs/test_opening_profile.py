"""One profile drives each opening device's model, readings and service calls."""

import pytest
from homeassistant.components.cover import CoverEntityFeature
from homeassistant.components.valve import ValveEntityFeature

from custom_components.sber_mqtt_bridge.command_schema import build_command_schema
from custom_components.sber_mqtt_bridge.devices.curtain import CurtainEntity
from custom_components.sber_mqtt_bridge.devices.valve import ValveEntity
from custom_components.sber_mqtt_bridge.devices.window_blind import WindowBlindEntity


def _fill(entity, flags, state="open", **attrs):
    entity.fill_by_ha_state({"state": state, "attributes": {"supported_features": flags, **attrs}})


def _states(entity):
    items = entity.to_sber_current_state()[entity.entity_id]["states"]
    return {s["key"]: s["value"] for s in items}


def _position(entity, value, key="open_percentage"):
    packet = {"type": "INTEGER", "integer_value": value}
    return entity.process_cmd({"states": [{"key": key, "value": packet}]})


@pytest.mark.parametrize(("cls", "domain"), [(ValveEntity, "valve"), (CurtainEntity, "cover")])
def test_position_appears_in_model_reading_and_command_together(cls, domain):
    entity = cls({"entity_id": f"{domain}.main", "name": "Opening"})
    flags = ValveEntityFeature if domain == "valve" else CoverEntityFeature
    basic = flags.OPEN | flags.CLOSE
    _fill(entity, basic, current_position=62)
    assert "open_percentage" not in entity.get_final_features_list()
    assert "open_percentage" not in entity.create_allowed_values_list()
    assert "open_percentage" not in _states(entity)
    assert not _position(entity, 37)
    assert not _position(entity, 37, "cover_position")
    assert entity.create_allowed_values_list()["open_set"]["enum_values"]["values"] == ["open", "close"]
    assert not entity.process_cmd({"states": [{"key": "open_set", "value": {"type": "ENUM", "enum_value": "stop"}}]})

    _fill(entity, basic | flags.SET_POSITION, "opening", current_position=62)
    assert "open_percentage" in entity.get_final_features_list()
    assert entity.create_allowed_values_list()["open_percentage"]["integer_values"] == {
        "min": "0",
        "max": "100",
        "step": "1",
    }
    assert _states(entity)["open_percentage"]["integer_value"] == "62"
    assert _states(entity)["open_state"]["enum_value"] == "opening"
    url = _position(entity, 37)[0]["url"]
    assert url["service"] == f"set_{domain}_position"
    assert url["service_data"]["position"] == 37
    assert not _position(entity, "broken")
    assert not _position(entity, True)
    _fill(entity, basic, current_position=99)
    assert not _position(entity, 37)


def test_removed_feature_cannot_be_controlled_via_legacy_alias():
    entity = CurtainEntity({"entity_id": "cover.main", "name": "Opening"})
    entity.removed_features = ["open_percentage"]
    _fill(entity, 15, current_position=58)
    assert "open_percentage" not in entity.get_final_features_list()
    assert not _position(entity, 37)
    assert not _position(entity, 37, "cover_position")


def test_blind_tilt_is_independent_of_position():
    entity = WindowBlindEntity({"entity_id": "cover.main", "name": "Blind"})
    _fill(
        entity,
        CoverEntityFeature.OPEN | CoverEntityFeature.CLOSE | CoverEntityFeature.SET_TILT_POSITION,
        current_tilt_position=11,
    )
    assert "open_percentage" not in entity.get_final_features_list()
    key = "light_transmission_percentage"
    assert _states(entity)[key]["integer_value"] == "11"
    url = _position(entity, 33, key)[0]["url"]
    assert url["service"] == "set_cover_tilt_position"
    assert url["service_data"]["tilt_position"] == 33


def test_binary_valve_without_flags_never_invents_position():
    entity = ValveEntity({"entity_id": "valve.main", "name": "Valve"})
    entity.fill_by_ha_state({"state": "open", "attributes": {"current_position": 60}})
    assert "open_percentage" not in entity.get_final_features_list()
    assert _states(entity)["open_state"]["enum_value"] == "open"
    assert not _position(entity, 37)


def test_mask_is_preserved_during_outage_and_actuator_can_lose_position():
    entity = ValveEntity({"entity_id": "valve.main", "name": "Valve"})
    _fill(entity, 15, current_position=62)
    before = entity.to_sber_state()["model"]
    _fill(entity, 15, current_position=78)
    assert entity.to_sber_state()["model"] == before
    entity.fill_by_ha_state({"state": "unavailable", "attributes": {}})
    assert entity.to_sber_state()["model"] == before
    assert "open_percentage" not in _states(entity)
    assert _states(entity)["open_state"]["enum_value"] == "open"
    _fill(entity, 3, current_position=78)
    assert entity.to_sber_state()["model"]["id"] != before["id"]
    assert not _position(entity, 37)


def test_valve_rejects_bad_percentages_and_undeclared_commands():
    entity = ValveEntity({"entity_id": "valve.main", "name": "Valve"})
    _fill(entity, 4, current_position=40)
    for invalid in (-1, 101, True, 21.5, "bad", {}):
        assert not _position(entity, invalid)
    assert "open_set" not in entity.get_final_features_list()
    assert _position(entity, "42")[0]["url"]["service_data"] == {"position": 42}


def test_blind_legacy_tilt_is_observed_but_cannot_be_controlled():
    entity = WindowBlindEntity({"entity_id": "cover.main", "name": "Blind"})
    entity.fill_by_ha_state({"state": "open", "attributes": {"current_tilt_position": 55}})
    key = "light_transmission_percentage"
    assert key in _states(entity)
    assert not _position(entity, 33, key)


def test_command_editor_distinguishes_reported_features_from_controls():
    entity = WindowBlindEntity({"entity_id": "cover.main", "name": "Blind"})
    entity.fill_by_ha_state({"state": "open", "attributes": {"current_tilt_position": 55, "speed": "low"}})
    assert {"light_transmission_percentage", "open_rate"} <= _states(entity).keys()
    assert {item["key"] for item in build_command_schema(entity)} == {"open_set", "open_percentage"}
    _fill(entity, 3 | CoverEntityFeature.SET_TILT_POSITION, current_tilt_position=55, speed="low")
    assert {item["key"] for item in build_command_schema(entity)} == {"open_set", "light_transmission_percentage"}
