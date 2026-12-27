"""Snapshot tests for Sber protocol JSON responses.

Uses syrupy to capture and verify JSON output stability. Run with
``--snapshot-update`` to regenerate baseline snapshots after intentional
protocol changes.
"""

from __future__ import annotations

import json

import pytest
from salute_mqtt_client import Snapshot, State, encode_status
from syrupy.assertion import SnapshotAssertion
from syrupy.extensions.amber import AmberSnapshotExtension

from custom_components.sber_mqtt_bridge import sber_protocol
from custom_components.sber_mqtt_bridge.devices.relay import RelayEntity
from custom_components.sber_mqtt_bridge.devices.sensor_temp import SensorTempEntity
from custom_components.sber_mqtt_bridge.sber_protocol import (
    build_devices_list_json,
    build_hub_device,
    build_states_list_json,
)


@pytest.fixture
def snapshot(snapshot: SnapshotAssertion) -> SnapshotAssertion:
    """Pin the plain syrupy extension so the snapshot directory is stable.

    ``pytest-homeassistant-custom-component`` ships Home Assistant's own
    ``snapshot`` fixture, whose extension overrides ``dirname()`` to
    ``snapshots/`` instead of syrupy's default ``__snapshots__/``.  Whether
    that override wins depends on the plugin version, so the effective
    directory silently differed between CI (0.13.316 — pinned in
    ``constraints.txt`` for Python 3.13 support) and newer local installs.
    The repo carried BOTH directories to paper over it until the duplicate
    was removed as dead code — which broke CI only.

    Forcing the plain extension makes the location deterministic: these are
    protocol-payload snapshots, not HA registry dumps, so none of HA's
    custom serializers apply.
    """
    return snapshot.use_extension(AmberSnapshotExtension)


@pytest.fixture(autouse=True)
def _pin_version_for_snapshots(monkeypatch: pytest.MonkeyPatch) -> None:
    """Pin the hub-device version so snapshots don't drift on every release bump.

    ``build_hub_device(version: str = VERSION, ...)`` binds ``VERSION`` to the
    default argument at import time, so monkeypatching the module constant
    has no effect. We wrap the function itself and force ``version="1.0.0"``,
    which makes the hub descriptor's ``hw_version`` / ``sw_version`` stable
    across patch/minor/major bumps. Without this the snapshot had to be
    regenerated after every release — historically that was forgotten and CI
    went red on each bump.
    """
    original = sber_protocol.build_hub_device

    def _frozen(*args: object, **kwargs: object) -> dict:
        kwargs.setdefault("version", "1.0.0")
        return original(*args, **kwargs)

    monkeypatch.setattr(sber_protocol, "build_hub_device", _frozen)


RELAY_ENTITY_DATA = {
    "entity_id": "switch.lamp",
    "name": "Lamp",
    "original_name": "Lamp",
    "area_id": "room1",
}

SENSOR_ENTITY_DATA = {
    "entity_id": "sensor.temp",
    "name": "Temperature",
    "original_name": "Temp",
    "area_id": "room1",
}

HA_STATE_ON = {
    "entity_id": "switch.lamp",
    "state": "on",
    "attributes": {"friendly_name": "Lamp"},
}

HA_STATE_TEMP = {
    "entity_id": "sensor.temp",
    "state": "22.5",
    "attributes": {"device_class": "temperature"},
}


def test_hub_device_snapshot(snapshot: SnapshotAssertion) -> None:
    """Hub device descriptor must match stored snapshot."""
    result = build_hub_device("1.0.0")
    assert result == snapshot


def test_devices_list_multiple_entities(snapshot: SnapshotAssertion) -> None:
    """Device list JSON with relay + sensor must match snapshot."""
    relay = RelayEntity(RELAY_ENTITY_DATA)
    relay.fill_by_ha_state(HA_STATE_ON)
    sensor = SensorTempEntity(SENSOR_ENTITY_DATA)
    sensor.fill_by_ha_state(HA_STATE_TEMP)

    entities = {"switch.lamp": relay, "sensor.temp": sensor}
    enabled = ["switch.lamp", "sensor.temp"]

    # Hub hierarchy explicitly ON: this snapshot documents the parent_id
    # payload.  Passing the flag rather than relying on the default keeps
    # the intent visible (the default is False — see issue #44).
    wire, valid, invalid = build_devices_list_json(entities, enabled, auto_parent_id=True)
    assert valid
    assert not invalid
    result = json.loads(wire)
    assert result == snapshot
    hub, *devices = result["devices"]
    assert Snapshot(devices, enabled, ready=True, hub=hub).encode() == wire


def test_devices_list_without_hub_hierarchy_has_no_parent_id() -> None:
    """With the hierarchy off (the default) no device carries parent_id.

    Issue #44: the reporter saw ``parent_id: "root"`` on every device after
    turning the toggle off.  The payload builder was in fact correct — the
    DevTools preview was not — but the builder's own default was ``True``,
    so any caller that forgot the argument re-enabled the hierarchy.
    """
    relay = RelayEntity(RELAY_ENTITY_DATA)
    relay.fill_by_ha_state(HA_STATE_ON)

    result = json.loads(build_devices_list_json({"switch.lamp": relay}, ["switch.lamp"])[0])

    children = [d for d in result["devices"] if d["id"] != "root"]
    assert children, "precondition: at least one child device"
    assert all("parent_id" not in d for d in children), (
        f"hierarchy is off by default, got {[d.get('parent_id') for d in children]}"
    )


def test_states_list_multiple_entities(snapshot: SnapshotAssertion) -> None:
    """States list JSON with relay + sensor must match snapshot."""
    relay = RelayEntity(RELAY_ENTITY_DATA)
    relay.fill_by_ha_state(HA_STATE_ON)
    sensor = SensorTempEntity(SENSOR_ENTITY_DATA)
    sensor.fill_by_ha_state(HA_STATE_TEMP)

    entities = {"switch.lamp": relay, "sensor.temp": sensor}
    enabled = ["switch.lamp", "sensor.temp"]

    wire, valid = build_states_list_json(entities, None, enabled)
    assert valid
    result = json.loads(wire)
    assert result == snapshot
    states = [State(key, device["states"]) for key, device in result["devices"].items()]
    assert encode_status(states) == wire


def test_devices_list_with_redefinitions(snapshot: SnapshotAssertion) -> None:
    """Device list JSON with name/home/room overrides must match snapshot."""
    relay = RelayEntity(RELAY_ENTITY_DATA)
    relay.fill_by_ha_state(HA_STATE_ON)

    entities = {"switch.lamp": relay}
    enabled = ["switch.lamp"]
    redefs = {"switch.lamp": {"home": "My Home", "room": "Kitchen", "name": "New Lamp"}}

    result = json.loads(build_devices_list_json(entities, enabled, redefs, auto_parent_id=True)[0])
    assert result == snapshot


def test_states_list_empty_fallback_root(snapshot: SnapshotAssertion) -> None:
    """States list JSON with no entities returns root fallback snapshot."""
    result = json.loads(build_states_list_json({}, None, [])[0])
    assert result == snapshot
