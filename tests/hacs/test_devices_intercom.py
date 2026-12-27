"""Tests for IntercomEntity -- Sber intercom device mapping."""

import unittest

from custom_components.sber_mqtt_bridge.devices.intercom import IntercomEntity
from custom_components.sber_mqtt_bridge.devices.on_off_entity import OnOffEntity

ENTITY_DATA = {"entity_id": "switch.intercom", "name": "Front Door Intercom"}


def _make_ha_state(state="on", **attrs):
    return {
        "entity_id": "switch.intercom",
        "state": state,
        "attributes": attrs,
    }


class TestIntercomCreate(unittest.TestCase):
    """Test IntercomEntity initialization."""

    def test_category(self):
        entity = IntercomEntity(ENTITY_DATA)
        self.assertEqual(entity.category, "intercom")

    def test_inherits_on_off_entity(self):
        entity = IntercomEntity(ENTITY_DATA)
        self.assertIsInstance(entity, OnOffEntity)

    def test_initial_state(self):
        entity = IntercomEntity(ENTITY_DATA)
        self.assertFalse(entity.current_state)

    def test_unlock_button_only_advertises_supported_capabilities(self):
        """A door button cannot detect calls or reject a call by itself."""
        entity = IntercomEntity({"entity_id": "button.open", "name": "Door"})
        entity.fill_by_ha_state({"entity_id": "button.open", "state": "unknown", "attributes": {}})
        self.assertEqual(sorted(entity.get_final_features_list()), ["online", "unlock"])
        states = entity.to_sber_current_state()["button.open"]["states"]
        self.assertNotIn("incoming_call", {row["key"] for row in states})

    def test_linked_ring_changes_without_operating_the_door(self):
        """An explicit call sensor takes precedence over the primary attribute."""
        entity = IntercomEntity(ENTITY_DATA)
        entity.register_link("incoming_call", "binary_sensor.ring")
        for value in ("on", "off", "unavailable", "unknown"):
            entity.update_linked_data("incoming_call", {"state": value, "attributes": {}})
            entity.fill_by_ha_state(_make_ha_state(incoming_call=value != "on"))
            self.assertEqual(sorted(entity.get_final_features_list()), ["incoming_call", "online", "unlock"])
            states = entity.to_sber_current_state()["switch.intercom"]["states"]
            self.assertEqual([s["value"]["bool_value"] for s in states if s["key"] == "incoming_call"], [value == "on"])


class TestIntercomFillState(unittest.TestCase):
    """Test fill_by_ha_state."""

    def test_on_state(self):
        entity = IntercomEntity(ENTITY_DATA)
        entity.fill_by_ha_state(_make_ha_state("on"))
        self.assertTrue(entity.current_state)

    def test_off_state(self):
        entity = IntercomEntity(ENTITY_DATA)
        entity.fill_by_ha_state(_make_ha_state("off"))
        self.assertFalse(entity.current_state)

    def test_reads_call_attrs(self):
        entity = IntercomEntity(ENTITY_DATA)
        entity.fill_by_ha_state(_make_ha_state("on", incoming_call=True))
        self.assertTrue(entity._incoming_call)


class TestIntercomToSberCurrentState(unittest.TestCase):
    """Test to_sber_current_state."""

    def test_state_includes_call_features(self):
        """Публикуется ``incoming_call``, но не недокументированный ``on_off``.

        Если ``on_off`` вернётся в пакет, Сбер получит ключ, которого у
        категории нет, — ровно тот случай, когда облако молча
        отбрасывает состояние вместе с остальным содержимым.
        """
        entity = IntercomEntity(ENTITY_DATA)
        entity.fill_by_ha_state(_make_ha_state("on", incoming_call=True))
        result = entity.to_sber_current_state()
        states = result["switch.intercom"]["states"]
        self.assertNotIn("on_off", {str(s["key"]) for s in states})
        call = next(s for s in states if s["key"] == "incoming_call")
        self.assertTrue(call["value"]["bool_value"])

    def test_command_only_features_have_no_state(self):
        """reject_call / unlock are command-only ENUM functions per the Sber
        spec («не хранит состояние устройства») — publishing them as BOOL
        states contradicted their declared type (issue #44 audit)."""
        entity = IntercomEntity(ENTITY_DATA)
        entity.fill_by_ha_state(_make_ha_state("on", incoming_call=True))
        states = entity.to_sber_current_state()["switch.intercom"]["states"]
        keys = [s["key"] for s in states]
        self.assertNotIn("reject_call", keys)
        self.assertNotIn("unlock", keys)

    def test_unavailable_offline(self):
        entity = IntercomEntity(ENTITY_DATA)
        entity.fill_by_ha_state(_make_ha_state("unavailable"))
        result = entity.to_sber_current_state()
        states = result["switch.intercom"]["states"]
        online = next(s for s in states if s["key"] == "online")
        self.assertFalse(online["value"]["bool_value"])


class TestIntercomProcessCmd(unittest.TestCase):
    """Test process_cmd."""

    def _make_entity(self, state="on", **attrs):
        entity = IntercomEntity(ENTITY_DATA)
        entity.fill_by_ha_state(_make_ha_state(state, **attrs))
        return entity

    def test_cmd_turn_on(self):
        entity = self._make_entity("off")
        result = entity.process_cmd({"states": [{"key": "on_off", "value": {"type": "BOOL", "bool_value": True}}]})
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["url"]["service"], "turn_on")
        self.assertEqual(result[0]["url"]["domain"], "switch")

    def test_cmd_turn_off(self):
        entity = self._make_entity("on")
        result = entity.process_cmd({"states": [{"key": "on_off", "value": {"type": "BOOL", "bool_value": False}}]})
        self.assertEqual(result[0]["url"]["service"], "turn_off")

    def test_cmd_read_only_keys_ignored(self):
        entity = self._make_entity()
        result = entity.process_cmd(
            {"states": [{"key": "incoming_call", "value": {"type": "BOOL", "bool_value": True}}]}
        )
        self.assertEqual(len(result), 0)

    def test_cmd_empty_states(self):
        entity = self._make_entity()
        result = entity.process_cmd({"states": []})
        self.assertEqual(result, [])

    def test_cmd_unlock_on_switch_turns_on(self):
        """unlock ENUM command on a switch-backed intercom maps to turn_on."""
        entity = self._make_entity()
        result = entity.process_cmd({"states": [{"key": "unlock", "value": {"type": "ENUM", "enum_value": "unlock"}}]})
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["url"]["service"], "turn_on")
        self.assertEqual(result[0]["url"]["domain"], "switch")

    def test_cmd_unlock_on_lock_uses_lock_unlock(self):
        """unlock ENUM command on a lock-backed intercom maps to lock.unlock."""
        entity = IntercomEntity({"entity_id": "lock.intercom", "name": "Intercom Lock"})
        entity.fill_by_ha_state({"entity_id": "lock.intercom", "state": "locked", "attributes": {}})
        result = entity.process_cmd({"states": [{"key": "unlock", "value": {"type": "ENUM", "enum_value": "unlock"}}]})
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["url"]["service"], "unlock")
        self.assertEqual(result[0]["url"]["domain"], "lock")

    def test_cmd_reject_call_acknowledged(self):
        """reject_call has no HA mapping — acknowledged via update_state."""
        entity = self._make_entity()
        result = entity.process_cmd(
            {"states": [{"key": "reject_call", "value": {"type": "ENUM", "enum_value": "reject"}}]}
        )
        self.assertEqual(result, [{"update_state": True}])

    def test_cmd_unlock_wrong_type_ignored(self):
        """unlock with a non-ENUM payload is ignored."""
        entity = self._make_entity()
        result = entity.process_cmd({"states": [{"key": "unlock", "value": {"type": "BOOL", "bool_value": True}}]})
        self.assertEqual(result, [])

    def test_unlock_requires_explicit_unlock_value(self):
        """Other or missing enum values must never operate a door."""
        for domain in ("button", "lock", "switch"):
            entity = IntercomEntity({"entity_id": f"{domain}.entry", "name": "Entry"})
            for value in ({"type": "ENUM"}, {"type": "ENUM", "enum_value": "lock"}, {"type": "BOOL"}):
                with self.subTest(domain=domain, value=value):
                    self.assertEqual(entity.process_cmd({"states": [{"key": "unlock", "value": value}]}), [])

    def test_cmd_unlock_on_button_uses_button_press(self):
        """unlock ENUM command on a button-backed intercom maps to button.press."""
        entity = IntercomEntity({"entity_id": "button.intercom_open", "name": "Intercom Open"})
        entity.fill_by_ha_state({"entity_id": "button.intercom_open", "state": "unknown", "attributes": {}})
        result = entity.process_cmd({"states": [{"key": "unlock", "value": {"type": "ENUM", "enum_value": "unlock"}}]})
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["url"]["service"], "press")
        self.assertEqual(result[0]["url"]["domain"], "button")
