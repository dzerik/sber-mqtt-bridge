"""End-to-end WebSocket API tests that run through the *whole* HA stack.

Every other WS test in this suite calls handlers directly (often via
``handler.__wrapped__``), which silently strips two production layers:

* the voluptuous schema attached by
  ``@websocket_api.websocket_command`` — HA validates the message
  *before* the handler ever sees it, so a broken or missing schema is
  invisible to a direct call;
* the ``require_admin`` wrapper applied at the single registration
  choke point in :func:`async_setup_websocket_api`.

Here nothing is stripped: a real ``hass`` runs a real
``websocket_api`` component, the integration is set up through
``hass.config_entries.async_setup`` (real ``SberBridge``, real entity
loading, real ``runtime_data``), and messages travel over a real
WebSocket connection created by ``hass_ws_client``.  Only the outermost
boundary — the aiomqtt reconnect loop — is neutralised, and the
transport is swapped for an in-memory recorder when a test needs to
observe publishes.

Three properties are asserted for the key command of every WS module
(``status``, ``devices_grouped``, ``entities``, ``links``, ``settings``,
``io_export``, ``raw``, ``log``, ``replay``, ``traces``, ``diffs``,
``validation``, ``diagnose`` — i.e. all of them):

a. a valid payload produces a successful result of the expected shape;
b. an invalid payload is rejected with ``invalid_format`` **and leaves
   no trace** — no option writes, no MQTT publishes, no HA service
   calls, no message-log entries;
c. a non-admin user gets ``unauthorized`` with the same absence of
   side effects.

Commands that mutate the config entry are additionally checked *past*
the answer frame: the entry must still be ``LOADED`` and the running
bridge must actually reflect the change, so dropping the hot apply
(options written, running bridge stale) fails here.

Plus two anti-regress sweeps over the *registered* command table, so a
newly added command that forgets its schema or its admin guard fails
the suite instead of shipping.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncGenerator, Callable
from datetime import timedelta
from typing import Any
from unittest.mock import patch

import aiomqtt
import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant, ServiceCall, callback
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import label_registry as lr
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
    async_mock_service,
)

import custom_components.sber_mqtt_bridge.websocket_api as ws_pkg
from custom_components.sber_mqtt_bridge import config_flow as cf
from custom_components.sber_mqtt_bridge.cloud_device_registry import OPTIONS_KEY
from custom_components.sber_mqtt_bridge.const import (
    CONF_ENTITY_LINKS,
    CONF_ENTITY_TYPE_OVERRIDES,
    CONF_EXPOSED_ENTITIES,
    CONF_HUB_AUTO_PARENT,
    CONF_SBER_BROKER,
    CONF_SBER_LOGIN,
    CONF_SBER_PASSWORD,
    CONF_SBER_PORT,
    CONF_SBER_VERIFY_SSL,
    DOMAIN,
    SBER_TOPIC_PREFIX,
    SETTINGS_DEFAULTS,
)
from custom_components.sber_mqtt_bridge.mqtt_client_service import MqttClientService
from custom_components.sber_mqtt_bridge.sber_bridge import ENTITY_CHANGES_PUBLISH_DELAY, SberBridge

WS_REGISTRY_KEY = "websocket_api"
"""``hass.data`` key under which HA stores ``{command: (handler, schema)}``."""

SBER_PREFIX = "sber_mqtt_bridge/"
"""Namespace prefix of every command owned by this integration."""

LAMP = "light.lamp"
LAMP_TEMP = "sensor.lamp_temp"
PUMP = "switch.pump"
LAMP_DEVICE_NAME = "Lamp device"
PUMP_DEVICE_NAME = "Pump device"
ERRORS_TOPIC = f"{SBER_TOPIC_PREFIX}/test/down/errors"
"""``down/errors`` topic of the bridge configured by the ``entry`` fixture."""


# ---------------------------------------------------------------------------
# Fakes / fixtures
# ---------------------------------------------------------------------------


class RecordingTransport:
    """In-memory stand-in for a connected ``aiomqtt.Client``.

    Only ``publish`` is exercised: the reconnect loop is disabled, so the
    bridge never subscribes or consumes through this object.
    """

    def __init__(self) -> None:
        """Start with an empty publish journal."""
        self.published: list[tuple[str, str | bytes]] = []

    async def publish(self, topic: str, payload: str | bytes) -> None:
        """Record an outbound publish instead of hitting the network."""
        self.published.append((topic, payload))


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations: Any) -> None:
    """Let HA load ``custom_components/sber_mqtt_bridge`` in every test."""
    return


@pytest.fixture(autouse=True)
def _no_mqtt_reconnect_loop(monkeypatch: pytest.MonkeyPatch) -> None:
    """Neutralise the endless MQTT reconnect task.

    Everything above the transport (entity loading, WS registration,
    option writes, dispatcher) still runs for real; only the network
    boundary is removed so ``async_block_till_done`` terminates.
    """

    async def _noop(self: SberBridge) -> None:
        return

    monkeypatch.setattr(SberBridge, "_mqtt_connection_loop", _noop)
    # The broker check of the entry setup is the same network boundary.
    monkeypatch.setattr(SberBridge, "async_connect", _noop)


def _register_devices(hass: HomeAssistant) -> None:
    """Create two HA devices with the entities the wizard tests need."""
    owner = MockConfigEntry(domain="test_devices")
    owner.add_to_hass(hass)
    device_reg = dr.async_get(hass)
    entity_reg = er.async_get(hass)

    lamp_device = device_reg.async_get_or_create(
        config_entry_id=owner.entry_id,
        identifiers={("test_devices", "lamp")},
        name=LAMP_DEVICE_NAME,
    )
    pump_device = device_reg.async_get_or_create(
        config_entry_id=owner.entry_id,
        identifiers={("test_devices", "pump")},
        name=PUMP_DEVICE_NAME,
    )

    entity_reg.async_get_or_create(
        "light",
        "test_devices",
        "lamp-uid",
        suggested_object_id="lamp",
        config_entry=owner,
        device_id=lamp_device.id,
    )
    entity_reg.async_get_or_create(
        "sensor",
        "test_devices",
        "lamp-temp-uid",
        suggested_object_id="lamp_temp",
        config_entry=owner,
        device_id=lamp_device.id,
        original_device_class="temperature",
    )
    entity_reg.async_get_or_create(
        "switch",
        "test_devices",
        "pump-uid",
        suggested_object_id="pump",
        original_name="Pump",
        config_entry=owner,
        device_id=pump_device.id,
    )

    hass.states.async_set(LAMP, "on", {"friendly_name": "Lamp", "supported_color_modes": ["brightness"]})
    hass.states.async_set(LAMP_TEMP, "21.5", {"device_class": "temperature", "unit_of_measurement": "°C"})
    hass.states.async_set(PUMP, "off", {"friendly_name": "Pump"})


@pytest.fixture
async def entry(hass: HomeAssistant) -> AsyncGenerator[MockConfigEntry]:
    """Set up the integration for real and yield its config entry."""
    assert await async_setup_component(hass, "frontend", {})
    _register_devices(hass)

    config_entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_SBER_LOGIN: "test",
            CONF_SBER_PASSWORD: "pass",
            CONF_SBER_BROKER: "broker.test",
            CONF_SBER_PORT: 8883,
            CONF_SBER_VERIFY_SSL: False,
        },
        options={CONF_EXPOSED_ENTITIES: [LAMP]},
        version=3,
    )
    config_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()

    yield config_entry

    if config_entry.state is ConfigEntryState.LOADED:
        await hass.config_entries.async_unload(config_entry.entry_id)
        await hass.async_block_till_done()


@pytest.fixture
def transport(entry: MockConfigEntry) -> RecordingTransport:
    """Attach a recording transport and mark the bridge as connected."""
    recorder = RecordingTransport()
    service = entry.runtime_data.bridge._mqtt_service
    service._client = recorder
    service._connected = True
    return recorder


@pytest.fixture
async def admin(hass: HomeAssistant, hass_ws_client: Any, entry: MockConfigEntry) -> Any:
    """WebSocket client authenticated as an admin user."""
    return await hass_ws_client(hass)


@pytest.fixture
async def guest(
    hass: HomeAssistant,
    hass_ws_client: Any,
    hass_read_only_access_token: str,
    entry: MockConfigEntry,
) -> Any:
    """WebSocket client authenticated as a *non-admin* user."""
    return await hass_ws_client(hass, hass_read_only_access_token)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


async def call(client: Any, command: str, **payload: Any) -> dict[str, Any]:
    """Send one command over the socket and return its ``result`` frame.

    Subscription commands keep pushing ``event`` frames onto the same
    socket; those are skipped so a sweep over every command stays in
    sync with the responses it is reading.
    """
    await client.send_json_auto_id({"type": f"{SBER_PREFIX}{command}", **payload})
    while True:
        message = await client.receive_json()
        if message["type"] == "result":
            return message


async def ok(client: Any, command: str, **payload: Any) -> Any:
    """Send a command and assert it succeeded; return ``result``."""
    response = await call(client, command, **payload)
    assert response["success"], f"{command} failed: {response.get('error')}"
    return response["result"]


def registered_commands(hass: HomeAssistant) -> dict[str, tuple[Any, Any]]:
    """Return ``{command: (handler, schema)}`` for this integration only."""
    handlers = hass.data[WS_REGISTRY_KEY]
    return {cmd: pair for cmd, pair in handlers.items() if cmd.startswith(SBER_PREFIX)}


class SideEffects:
    """Snapshot of everything a WS command is able to mutate.

    Comparing two snapshots is how "the handler never ran" is proven:
    option writes, MQTT publishes, DevTools log entries and HA service
    calls are the complete set of observable effects of these commands.
    """

    def __init__(
        self,
        config_entry: MockConfigEntry,
        recorder: RecordingTransport,
        service_calls: list[ServiceCall],
    ) -> None:
        """Capture the current state of all four effect channels."""
        bridge = config_entry.runtime_data.bridge
        self.options = json.dumps(dict(config_entry.options), sort_keys=True, default=str)
        self.published = list(recorder.published)
        self.log_size = len(bridge.message_log)
        self.service_calls = len(service_calls)
        self.entity_ids = list(bridge.enabled_entity_ids)

    def assert_same_as(self, other: SideEffects, context: str) -> None:
        """Fail with a precise message if any effect channel differs."""
        assert self.options == other.options, f"{context}: entry.options mutated"
        assert self.published == other.published, f"{context}: MQTT publish happened"
        assert self.log_size == other.log_size, f"{context}: message log grew"
        assert self.service_calls == other.service_calls, f"{context}: HA service was called"
        assert self.entity_ids == other.entity_ids, f"{context}: exposed entity set changed"


@pytest.fixture
def snapshot(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    transport: RecordingTransport,
) -> Callable[[], SideEffects]:
    """Return a callable producing a fresh :class:`SideEffects` snapshot."""
    light_calls = async_mock_service(hass, "light", "turn_on")
    switch_calls = async_mock_service(hass, "switch", "turn_on")

    def _take() -> SideEffects:
        return SideEffects(entry, transport, [*light_calls, *switch_calls])

    return _take


def _command_payload() -> str:
    """Return a Sber ``commands`` payload that switches the lamp on."""
    return json.dumps(
        {
            "devices": {
                LAMP: {
                    "states": [
                        {"key": "on_off", "value": {"type": "BOOL", "bool_value": True}},
                    ],
                }
            }
        }
    )


# ---------------------------------------------------------------------------
# Reload safety — the defect this used to pin is now fixed in production
# ---------------------------------------------------------------------------


async def test_reload_triggering_command_keeps_entry_loaded(
    hass: HomeAssistant,
    admin: Any,
    entry: MockConfigEntry,
) -> None:
    """Changing a category must leave the entry loaded and the API callable."""
    await ok(admin, "set_override", entity_id=LAMP, category="led_strip")
    await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.LOADED, (
        f"entry left in {entry.state} after a reload-triggering command: {entry.reason}"
    )
    assert (await ok(admin, "status"))["entities_count"] == 1


# ---------------------------------------------------------------------------
# (a) Valid calls — one per WS module, real schema + real admin gate
# ---------------------------------------------------------------------------


class TestStatusModule:
    """``status.py`` — status / devices / device_detail."""

    async def test_status_reports_the_full_contract(self, admin: Any, entry: MockConfigEntry) -> None:
        """Every field the panel renders is pinned to the known fixture state.

        The bridge here is *not* connected (no ``transport`` fixture) and
        the single exposed entity was never acknowledged, so all values
        are exactly determined — no ``in {...}`` escape hatches.
        """
        from custom_components.sber_mqtt_bridge.sber_protocol import VERSION

        result = await ok(admin, "status")

        assert result["connected"] is False
        assert result["phase"] == "connecting"
        assert result["version"] == VERSION
        assert result["entities_count"] == 1
        assert result["unacknowledged"] == [LAMP]
        assert result["stats"]["acknowledged_entities"] == []
        assert result["hub"] == {
            "id": "root",
            "name": "Home Assistant Bridge",
            "home": "test home",
            "room": "test home",
            "version": VERSION,
            "is_online": False,
            "children_count": 1,
            "auto_parent_id": SETTINGS_DEFAULTS[CONF_HUB_AUTO_PARENT],
        }

    async def test_export_issue_missing_primary(self, admin: Any) -> None:
        """A missing selection remains visible and cleanup only drops its own metadata."""
        gone = "light.gone"
        links = {"temperature": "sensor.old"}
        await ok(
            admin,
            "import",
            config={
                "exposed_entities": [LAMP, gone],
                "redefinitions": {gone: {"name": "Свет", "room": "Зал"}, LAMP: {"name": "Лампа"}},
                "entity_links": {gone: links, LAMP: {"temperature": LAMP_TEMP}},
            },
        )
        status = await ok(admin, "status")
        assert status["configured_count"] == 2
        assert status["entities_count"] == 1
        assert status["export_issues"] == [
            {
                "kind": "missing_entity",
                "entity_id": gone,
                "name": "Свет",
                "room": "Зал",
                "links": links,
                "missing_roles": ["temperature"],
                "last": False,
            }
        ]
        issue = status["export_issues"][0]
        before = await ok(admin, "export")
        response = await call(admin, "remove_entities", entity_ids=[LAMP, gone], expected_issue=issue)
        assert response["error"]["code"] == "stale_export"
        assert await ok(admin, "export") == before
        await ok(admin, "remove_entities", entity_ids=[gone], expected_issue=issue)
        result = await ok(admin, "export")
        assert result["exposed_entities"] == [LAMP]
        assert result["redefinitions"] == {LAMP: {"name": "Лампа"}}
        assert result["entity_links"] == {LAMP: {"temperature": LAMP_TEMP}}
        assert (await ok(admin, "status"))["export_issues"] == []

    async def test_export_issue_link(self, admin: Any, hass: HomeAssistant) -> None:
        """Only the requested stale role can be removed, even with concurrent edits."""
        gone = "sensor.removed"
        links = {"temperature": LAMP_TEMP, "humidity": gone}
        await ok(admin, "set_entity_links", entity_id=LAMP, links=links)
        (issue,) = (await ok(admin, "status"))["export_issues"]
        assert issue["kind"] == "missing_link"
        assert issue["entity_id"] == LAMP
        assert issue["role"] == "humidity"
        assert issue["linked_id"] == gone
        assert issue["links"] == links
        remaining = {"temperature": LAMP_TEMP}
        for stale in [{}, remaining]:
            if stale:
                hass.states.async_set(gone, "unavailable")
            response = await call(admin, "set_entity_links", entity_id=LAMP, links=stale, expected_issue=issue)
            assert response["error"]["code"] == "stale_export"
            assert (await ok(admin, "export"))["entity_links"] == {LAMP: links}
        hass.states.async_remove(gone)
        changed = {**links, "power": "sensor.extra"}
        await ok(admin, "set_entity_links", entity_id=LAMP, links=changed)
        response = await call(admin, "set_entity_links", entity_id=LAMP, links=remaining, expected_issue=issue)
        assert response["error"]["code"] == "stale_export"
        assert (await ok(admin, "export"))["entity_links"] == {LAMP: changed}
        await ok(admin, "set_entity_links", entity_id=LAMP, links=links)
        await ok(admin, "set_entity_links", entity_id=LAMP, links=remaining, expected_issue=issue)
        assert (await ok(admin, "export"))["entity_links"] == {LAMP: remaining}
        assert (await ok(admin, "status"))["export_issues"] == []

    async def test_export_issue_recheck(self, admin: Any, hass: HomeAssistant) -> None:
        """Warn separately for the last selection and recheck state and registry."""
        gone = "light.removed"
        await ok(admin, "import", config={"exposed_entities": [LAMP, gone]})
        (issue,) = (await ok(admin, "status"))["export_issues"]
        await ok(admin, "remove_entities", entity_ids=[LAMP])
        response = await call(admin, "remove_entities", entity_ids=[gone], expected_issue=issue)
        assert response["error"]["code"] == "stale_export"
        (last,) = (await ok(admin, "status"))["export_issues"]
        assert last["last"] is True
        er.async_get(hass).async_get_or_create("light", "test_devices", "removed", suggested_object_id="removed")
        response = await call(admin, "remove_entities", entity_ids=[gone], expected_issue=last)
        assert response["error"]["code"] == "stale_export"
        assert (await ok(admin, "export"))["exposed_entities"] == [gone]
        assert (await ok(admin, "status"))["export_issues"] == []

    async def test_export_issue_offline(self, admin: Any, hass: HomeAssistant) -> None:
        """An offline, registry-only or state-only entity is not missing."""
        hass.states.async_remove(LAMP_TEMP)
        hass.states.async_set(LAMP, "unavailable")
        hass.states.async_set("sensor.other", "unknown")
        await ok(
            admin,
            "set_entity_links",
            entity_id=LAMP,
            links={
                "temperature": LAMP_TEMP,
                "humidity": "sensor.other",
            },
        )
        assert (await ok(admin, "status"))["export_issues"] == []

    async def test_export_issue_pause_missing(
        self, hass: HomeAssistant, admin: Any, transport: RecordingTransport
    ) -> None:
        """Pause an absent ID without deleting its metadata. Only live IDs reach MQTT."""
        gone = "light.gone"
        await ok(
            admin,
            "import",
            config={
                "exposed_entities": [LAMP, gone],
                "redefinitions": {gone: {"room": "Зал", "name": "Свет"}},
                "entity_links": {gone: {"temperature": "sensor.gone"}},
            },
        )
        before = await ok(admin, "export")
        (issue,) = (await ok(admin, "status"))["export_issues"]
        await ok(admin, "set_publication", entity_id=gone, enabled=False, active_count=2, expected_issue=issue)
        _fire_entity_changes_publish(hass)
        await hass.async_block_till_done()
        configs = [json.loads(body) for topic, body in transport.published if topic == CONFIG_TOPIC]
        assert [row["id"] for row in configs[-1]["devices"]] == ["root", LAMP]
        status = await ok(admin, "status")
        assert status["export_issues"] == []
        assert status["active_count"] == 1
        (paused,) = status["paused_entities"]
        assert paused["absent"] is True
        assert paused["name"] == "Свет"
        assert paused["missing_roles"] == ["temperature"]
        assert (await ok(admin, "export")) == {**before, "paused_entities": [gone]}
        response = await call(
            admin, "set_publication", entity_id=gone, enabled=True, active_count=1, expected_issue=paused
        )
        assert response["error"]["code"] == "stale_export"
        await ok(admin, "remove_entities", entity_ids=[gone], expected_issue=paused)
        assert (await ok(admin, "status"))["paused_entities"] == []
        assert gone not in (await ok(admin, "export"))["redefinitions"]

    async def test_export_issue_pause_round_trip(
        self, hass: HomeAssistant, admin: Any, entry: MockConfigEntry, transport: RecordingTransport
    ) -> None:
        """Pause the last device, reload and resume without losing the selection or links."""
        await ok(
            admin,
            "import",
            config={"entity_links": {LAMP: {"temperature": LAMP_TEMP}}, "redefinitions": {LAMP: {"room": "Зал"}}},
        )
        before = await ok(admin, "export")
        stale = await call(admin, "set_publication", entity_id=LAMP, enabled=False, active_count=2)
        assert stale["error"]["code"] == "stale_export"
        await ok(admin, "set_publication", entity_id=LAMP, enabled=False, active_count=1)
        _fire_entity_changes_publish(hass)
        await hass.async_block_till_done()
        configs = [json.loads(body) for topic, body in transport.published if topic == CONFIG_TOPIC]
        assert [row["id"] for row in configs[-1]["devices"]] == ["root"]
        paused_config = await ok(admin, "export")
        assert paused_config == {**before, "paused_entities": [LAMP]}
        assert await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()
        assert entry.runtime_data.bridge.enabled_entity_ids == []
        (paused,) = (await ok(admin, "status"))["paused_entities"]
        await ok(admin, "set_publication", entity_id=LAMP, enabled=True, active_count=0, expected_issue=paused)
        assert entry.runtime_data.bridge.enabled_entity_ids == [LAMP]
        assert await ok(admin, "export") == before
        await ok(admin, "import", config=paused_config)
        assert entry.runtime_data.bridge.enabled_entity_ids == []
        await ok(admin, "clear_all")
        assert (await ok(admin, "status"))["paused_entities"] == []

    async def test_export_issue_paused_sensor_cannot_leak_through_a_link(
        self, admin: Any, entry: MockConfigEntry
    ) -> None:
        """A conflicting old import must not publish the paused sensor as a companion."""
        links = {LAMP: {"temperature": LAMP_TEMP}}
        await ok(
            admin,
            "import",
            config={
                "exposed_entities": [LAMP, LAMP_TEMP],
                "paused_entities": [LAMP_TEMP],
                "entity_links": links,
            },
        )
        bridge = entry.runtime_data.bridge
        assert bridge.enabled_entity_ids == [LAMP]
        assert LAMP_TEMP not in bridge.linked_entity_ids
        assert (await ok(admin, "export"))["entity_links"] == links

    async def test_export_issue_pause_invalid(self, admin: Any) -> None:
        """Reject foreign IDs, stale confirmations and accidental empty exports."""
        before = await ok(admin, "export")
        result = await call(admin, "import", config={"paused_entities": [PUMP]})
        assert result["error"]["code"] == "invalid_config"
        await ok(admin, "add_entities", entity_ids=[PUMP])
        await ok(admin, "set_publication", entity_id=PUMP, enabled=False, active_count=2)
        stale = await call(admin, "remove_entities", entity_ids=[LAMP], expected_active_count=2)
        assert stale["error"]["code"] == "stale_export"
        await ok(admin, "remove_entities", entity_ids=[LAMP], expected_active_count=1)
        assert (await ok(admin, "status"))["active_count"] == 0
        await ok(admin, "import", config=before)
        assert await ok(admin, "export") == before

    async def test_status_health_is_unhealthy_while_disconnected(self, admin: Any) -> None:
        """No MQTT link ⇒ ``unhealthy``, whatever else is going on."""
        health = (await ok(admin, "status"))["health"]

        assert health["score"] == "unhealthy"
        assert "disconnected" in health["issues"]
        assert "1 entities never confirmed by Sber" in health["issues"]

    async def test_status_health_is_degraded_when_connected_but_unacknowledged(
        self, admin: Any, transport: RecordingTransport
    ) -> None:
        """Connected with a device Sber never acked ⇒ ``degraded``."""
        health = (await ok(admin, "status"))["health"]

        assert health["score"] == "degraded"
        assert health["issues"] == ["1 entities never confirmed by Sber"]

    async def test_status_reports_another_bridge_on_the_same_account(
        self, hass: HomeAssistant, admin: Any, transport: RecordingTransport
    ) -> None:
        """A second HA → Sber bridge is surfaced in status and lowers health (issue #63)."""
        MockConfigEntry(domain="sber_mqtt", data={"mqtt_login": "test"}, title="Sber MQTT").add_to_hass(hass)

        result = await ok(admin, "status")

        assert result["conflicts"] == [{"domain": "sber_mqtt", "title": "Sber MQTT", "same_account": True}]
        assert result["health"]["score"] == "degraded"
        assert "1 other Sber bridge(s) installed" in result["health"]["issues"]

    async def test_status_health_survives_a_restart(
        self, admin: Any, entry: MockConfigEntry, transport: RecordingTransport
    ) -> None:
        """Перезапуск HA не должен портить оценку здоровья моста.

        Отметка подтверждения живёт в памяти и после рестарта пуста, но
        список устройств, о которых облако спрашивало, сохраняется в
        настройках записи. Раньше мост считал такое состояние
        «degraded» и писал пользователю, что устройства не приняты, —
        ровно то, о чём сообщили в issue #57. Если тест упадёт, ложная
        тревога вернётся после каждой перезагрузки.
        """
        bridge = entry.runtime_data.bridge
        # Ровно состояние сразу после перезапуска: подтверждений в этой
        # сессии нет, но облако про устройство спрашивало раньше.
        bridge._stats.acknowledged_entities.clear()
        bridge._cloud_devices.note_cloud_reported([LAMP])

        health = (await ok(admin, "status"))["health"]

        assert health["score"] == "healthy"
        assert health["issues"] == []

    async def test_status_health_is_healthy_when_connected_and_acknowledged(
        self, admin: Any, entry: MockConfigEntry, transport: RecordingTransport
    ) -> None:
        """Connected, everything acked, no errors ⇒ ``healthy`` with no issues."""
        entry.runtime_data.bridge._stats.acknowledged_entities.add(LAMP)

        health = (await ok(admin, "status"))["health"]

        assert health["score"] == "healthy"
        assert health["issues"] == []

    async def test_status_health_degrades_on_sber_errors(
        self, admin: Any, entry: MockConfigEntry, transport: RecordingTransport
    ) -> None:
        """A connected, fully acked bridge still degrades on Sber errors."""
        bridge = entry.runtime_data.bridge
        bridge._stats.acknowledged_entities.add(LAMP)
        bridge._stats.errors_from_sber = 2
        bridge._stats.publish_errors = 3

        health = (await ok(admin, "status"))["health"]

        assert health["score"] == "degraded"
        assert health["issues"] == ["2 Sber error(s)", "3 publish error(s)"]

    async def test_devices_lists_the_exposed_entity(self, admin: Any) -> None:
        result = await ok(admin, "devices")
        assert [device["entity_id"] for device in result["devices"]] == [LAMP]
        assert result["total"] == 1

    async def test_device_detail_returns_sber_model(self, admin: Any) -> None:
        result = await ok(admin, "device_detail", entity_id=LAMP)
        assert result["entity_id"] == LAMP
        assert result["sber_category"] == "light"
        assert result["ha_state"] == "on"
        assert result["device_info"]["name"] == LAMP_DEVICE_NAME

    async def test_device_detail_unknown_entity_is_not_found(self, admin: Any) -> None:
        """Handler-level error (not schema): well-formed but unknown entity."""
        response = await call(admin, "device_detail", entity_id="light.ghost")
        assert response["success"] is False
        assert response["error"]["code"] == "not_found"

    async def test_devices_carry_the_links_of_a_linked_primary(
        self, hass: HomeAssistant, admin: Any, entry: MockConfigEntry
    ) -> None:
        """The device list shows which sensors a device borrows its readings from."""
        await ok(admin, "set_entity_links", entity_id=LAMP, links={"temperature": LAMP_TEMP})
        await hass.async_block_till_done()

        (lamp,) = (await ok(admin, "devices"))["devices"]

        assert lamp["linked_entities"] == {"temperature": LAMP_TEMP}

    async def test_related_sensors_lists_same_device_sensors_only(self, hass: HomeAssistant, admin: Any) -> None:
        """Siblings of the lamp are offered; a device-less or unknown entity has none."""
        er.async_get(hass).async_get_or_create("sensor", "test_devices", "loose", suggested_object_id="loose")

        lamp = await ok(admin, "related_sensors", entity_id=LAMP)
        loose = await ok(admin, "related_sensors", entity_id="sensor.loose")
        unknown = await ok(admin, "related_sensors", entity_id="sensor.nowhere")

        assert [sensor["entity_id"] for sensor in lamp["sensors"]] == [LAMP_TEMP]
        assert loose == {"sensors": []}
        assert unknown == {"sensors": []}

    async def test_device_detail_of_an_entity_that_never_reported(
        self, hass: HomeAssistant, admin: Any, entry: MockConfigEntry
    ) -> None:
        """An exposed entity without HA state still opens: empty model, no state, no device.

        Such an entity cannot produce a Sber descriptor yet; the dialog must
        say so instead of failing the whole request.
        """
        er.async_get(hass).async_get_or_create("switch", "test_devices", "silent", suggested_object_id="silent")
        await ok(admin, "add_entities", entity_ids=["switch.silent"])
        await hass.async_block_till_done()
        assert "switch.silent" in entry.runtime_data.bridge.entities

        detail = await ok(admin, "device_detail", entity_id="switch.silent")

        assert detail["is_filled"] is False
        assert detail["sber_model"] == {}
        assert detail["ha_state"] is None
        assert detail["ha_attributes"] == {}
        assert "device_info" not in detail

    async def test_device_detail_survives_an_entity_that_cannot_build_its_state(
        self, admin: Any, entry: MockConfigEntry
    ) -> None:
        """A device class raising while serialising its state costs only that section."""
        lamp = entry.runtime_data.bridge.entities[LAMP]
        with patch.object(lamp, "to_sber_current_state", side_effect=ValueError("broken attribute")):
            detail = await ok(admin, "device_detail", entity_id=LAMP)

        assert detail["sber_states"] == []
        assert detail["sber_model"]["category"] == "light"
        assert detail["ha_state"] == "on"

    async def test_device_detail_names_links_the_same_way_whatever_is_left_of_them(
        self, hass: HomeAssistant, admin: Any, entry: MockConfigEntry
    ) -> None:
        """A link keeps a readable name when its sensor lost its state or vanished entirely."""
        entity_reg = er.async_get(hass)
        entity_reg.async_get_or_create(
            "sensor",
            "test_devices",
            "lamp-battery-uid",
            suggested_object_id="lamp_battery",
            original_name="Lamp battery",
            original_device_class="battery",
        )
        links = {"temperature": LAMP_TEMP, "battery": "sensor.lamp_battery", "signal_strength": "sensor.gone"}
        await ok(admin, "set_entity_links", entity_id=LAMP, links=links)
        await hass.async_block_till_done()

        detail = await ok(admin, "device_detail", entity_id=LAMP)
        by_role = {link["role"]: link for link in detail["linked_entities"]}

        # State present → HA's friendly name (none set, so the id).
        assert by_role["temperature"]["friendly_name"] == LAMP_TEMP
        assert by_role["temperature"]["state"] == "21.5"
        # Registry only → the registry name.
        assert by_role["battery"]["friendly_name"] == "Lamp battery"
        assert by_role["battery"]["state"] is None
        assert by_role["battery"]["device_class"] == "battery"
        # Neither → the entity id itself.
        assert by_role["signal_strength"] == {
            "role": "signal_strength",
            "entity_id": "sensor.gone",
            "friendly_name": "sensor.gone",
            "state": None,
            "device_class": None,
        }

    async def test_device_detail_includes_the_sber_side_name_and_room(self, admin: Any) -> None:
        """What the user renamed for Sber is shown next to the HA data."""
        await ok(admin, "update_redefinitions", entity_id=LAMP, name="Люстра", room="Зал")

        detail = await ok(admin, "device_detail", entity_id=LAMP)

        assert detail["redefinitions"] == {"name": "Люстра", "room": "Зал"}


class TestDevicesGroupedModule:
    """``devices_grouped.py`` — the add-device wizard."""

    @pytest.mark.parametrize(
        ("channels", "platform", "path"), [(3, "zha", "wizard"), (2, "zha", "by_domain"), (3, "mqtt", "add_all")]
    )
    async def test_multichannel_exports_independent_switches(
        self,
        hass: HomeAssistant,
        admin: Any,
        entry: MockConfigEntry,
        transport: RecordingTransport,
        channels: int,
        platform: str,
        path: str,
    ) -> None:
        """Exercise HA discovery, hot apply, the MQTT config and separate state vectors (#96)."""
        owner = MockConfigEntry(domain=platform)
        owner.add_to_hass(hass)
        device = dr.async_get(hass).async_get_or_create(
            config_entry_id=owner.entry_id,
            identifiers={(platform, "tuya-96")},
            name="Выключатель",
            manufacturer="_TZ3000_09gto2zn",
            model="TS0013",
        )
        ids = []
        for n in range(1, channels + 1):
            ent = er.async_get(hass).async_get_or_create(
                "light",
                platform,
                f"channel_{n}",
                suggested_object_id=f"tz3000_09gto2zn_ts0013_channel_{n}",
                config_entry=owner,
                device_id=device.id,
                original_name=f"Клавиша {n}",
                capabilities={"supported_color_modes": ["onoff"]},
            )
            ids.append(ent.entity_id)
            hass.states.async_set(
                ent.entity_id,
                "on" if n == 2 else "off",
                {"friendly_name": f"Клавиша {n}", "supported_color_modes": ["onoff"]},
            )
        await hass.async_block_till_done()
        bridge = entry.runtime_data.bridge
        if path == "wizard":
            for i, eid in enumerate(ids):
                result = await ok(admin, "list_devices_for_category", category="light")
                card = next(g for g in result["devices"] if g["device_id"] == device.id)
                offers = [card["primary"], *card["primary_alternatives"]]
                assert {o["entity_id"] for o in offers} == set(ids[i:])
                assert not card["already_exposed"]
                added = await ok(
                    admin,
                    "add_ha_device",
                    device_id=device.id,
                    primary_entity_id=eid,
                    category="light",
                    name=f"Клавиша {i + 1}",
                    room=f"Комната {i + 1}",
                )
                assert added["success"]
                await hass.async_block_till_done()
        else:
            flow = hass.config_entries.options
            fid = (await flow.async_init(entry.entry_id))["flow_id"]
            await flow.async_configure(fid, {"action": "advanced"})
            await flow.async_configure(fid, {"next_step_id": "select_entities_menu"})
            preview = await flow.async_configure(fid, {"selection_mode": path})
            if path == "by_domain":
                preview = await flow.async_configure(fid, {"domains": ["light"]})
            assert preview["step_id"] == "bulk_preview"
            await flow.async_configure(fid, {"additions": ids})
            await hass.async_block_till_done()
        assert entry.runtime_data.bridge is bridge
        assert set(entry.options[CONF_EXPOSED_ENTITIES]) == {LAMP, *ids}
        transport.published.clear()
        await ok(admin, "republish")
        await hass.async_block_till_done()
        configs = [json.loads(body) for topic, body in transport.published if topic == CONFIG_TOPIC]
        final = [d for d in configs[-1]["devices"] if d["id"] in ids]
        assert len(final) == channels
        assert {d["id"] for d in final} == set(ids)
        if path == "wizard":
            actual = {d["id"]: (d["name"], d["room"]) for d in final}
            assert actual == {eid: (f"Клавиша {n}", f"Комната {n}") for n, eid in enumerate(ids, 1)}
        states = json.loads((await ok(admin, "raw_states"))["payload"])["devices"]
        for n, eid in enumerate(ids, start=1):
            values = {s["key"]: s["value"] for s in states[eid]["states"]}
            assert values["on_off"]["bool_value"] is (n == 2)

        calls = async_mock_service(hass, "light", "turn_on")
        command = json.loads(_command_payload())["devices"][LAMP]
        payload = json.dumps({"devices": {ids[-1]: command}})
        await ok(admin, "inject_sber_message", topic="commands", payload=payload)
        await hass.async_block_till_done()
        assert [c.data["entity_id"] for c in calls] == [ids[-1]]

    async def test_list_categories_contains_light(self, admin: Any) -> None:
        result = await ok(admin, "list_categories")
        assert "light" in {category["id"] for category in result["categories"]}

    async def test_child_keeps_identity_and_uses_parent_model(self, hass: HomeAssistant, admin: Any) -> None:
        registry = dr.async_get(hass)
        if not hasattr(registry, "async_get_or_create_child"):
            pytest.skip("This HA release has no child devices")
        owner = MockConfigEntry(domain="multi_output")
        owner.add_to_hass(hass)
        parent = registry.async_get_or_create(
            config_entry_id=owner.entry_id, identifiers={("multi_output", "master")}, model="Strip", manufacturer="Acme"
        )
        child = registry.async_get_or_create_child(
            config_entry_id=owner.entry_id,
            identifiers={("multi_output", "port")},
            parent_device_id=parent.id,
            name="Port",
        )
        channel = er.async_get(hass).async_get_or_create(
            "light", "multi_output", "child", config_entry=owner, device_id=child.id, suggested_object_id="port"
        )
        result = await ok(admin, "list_devices_for_category", category="light")
        group = next(g for g in result["devices"] if g["primary"]["entity_id"] == channel.entity_id)
        assert group["device_id"] == child.id
        assert group["name"] == "Port"
        assert group["model"] == "Strip"
        assert group["manufacturer"] == "Acme"

    async def test_list_devices_for_category(self, admin: Any) -> None:
        result = await ok(admin, "list_devices_for_category", category="light")
        assert result["category"] == "light"
        assert result["summary"]["total"] == 1
        device = result["devices"][0]
        assert device["primary"]["entity_id"] == LAMP
        assert device["already_exposed"] is True

    async def test_temperature_wizard_preserves_legacy_model(self, hass, admin, entry):
        """Editing a legacy export must not implicitly change its Sber model."""
        await ok(admin, "import", config={"exposed_entities": [LAMP_TEMP]})
        await hass.async_block_till_done()
        await ok(
            admin,
            "add_ha_device",
            device_id=er.async_get(hass).async_get(LAMP_TEMP).device_id,
            primary_entity_id=LAMP_TEMP,
            category="sensor_temp",
        )
        assert "temp_unit_view" not in entry.options.get("gate_options", {}).get(LAMP_TEMP, {})

    async def test_add_ha_device_persists_options(
        self, hass: HomeAssistant, admin: Any, entry: MockConfigEntry
    ) -> None:
        """Options are written *and* hot-applied to the running bridge.

        ``ws_add_ha_device`` deliberately avoids a full entry reload (it
        would tear the sidebar panel down mid-wizard) and hot-applies the
        change instead — so the same "did it actually take effect?"
        question applies, just against the same bridge object.
        """
        bridge_before = entry.runtime_data.bridge

        result = await ok(
            admin,
            "add_ha_device",
            device_id=er.async_get(hass).async_get(PUMP).device_id,
            primary_entity_id=PUMP,
            category="relay",
            name="Насос",
        )
        await hass.async_block_till_done()

        assert result["success"] is True
        assert PUMP in entry.options[CONF_EXPOSED_ENTITIES]
        assert entry.options[CONF_ENTITY_TYPE_OVERRIDES][PUMP] == "relay"
        assert entry.options["redefinitions"][PUMP]["name"] == "Насос"

        assert entry.state is ConfigEntryState.LOADED
        bridge = entry.runtime_data.bridge
        assert bridge is bridge_before, "wizard must hot-reload, not tear the entry down"
        assert bridge.enabled_entity_ids == [LAMP, PUMP], "hot reload skipped — bridge unaware of the new device"
        assert bridge.entities[PUMP].category == "relay"
        # The redefined display name is kept in the bridge's redefinition
        # store (the publisher applies it when serialising for Sber), so
        # this is where a lost hot-reload of redefinitions shows up.
        assert bridge.redefinitions[PUMP]["name"] == "Насос"

    async def test_suggest_links_offers_the_same_device_sibling(self, hass: HomeAssistant, admin: Any) -> None:
        """The lamp's sibling sensor is offered with its resolved role.

        The sibling is a *battery* sensor because that is a role
        ``light`` actually accepts (``SENSOR_LINK_ROLES``), so both the
        candidate list and ``allowed_roles`` are fully determined.
        """
        entity_reg = er.async_get(hass)
        battery = entity_reg.async_get_or_create(
            "sensor",
            "test_devices",
            "lamp-battery-uid",
            suggested_object_id="lamp_battery",
            device_id=entity_reg.async_get(LAMP).device_id,
            original_device_class="battery",
        ).entity_id

        result = await ok(admin, "suggest_links", entity_id=LAMP)

        assert result["category"] == "light"
        assert "battery" in result["allowed_roles"]
        offered = {c["entity_id"]: c for c in result["candidates"]}
        assert battery in offered, result["candidates"]
        assert offered[battery]["suggested_role"] == "battery"
        assert offered[battery]["same_device"] is True
        assert offered[battery]["currently_linked"] is False

    async def test_suggest_links_for_a_device_less_entity_is_empty(self, hass: HomeAssistant, admin: Any) -> None:
        """An entity with no HA device has nothing to suggest — and no crash."""
        hass.states.async_set("light.orphan", "on")

        result = await ok(admin, "suggest_links", entity_id="light.orphan")

        assert result == {"candidates": [], "allowed_roles": [], "category": ""}


class TestHeatingWizard:
    """Exercise classless thermostats through HA registries, WebSocket and the running bridge."""

    @pytest.mark.parametrize("category", ["hvac_radiator", "hvac_heater", "hvac_underfloor_heating"])
    async def test_manual_category_survives_reload(
        self, hass: HomeAssistant, admin: Any, entry: MockConfigEntry, category: str
    ) -> None:
        """Both listing and add must accept a climate with no declared class (#92)."""
        owner = MockConfigEntry(domain="mqtt")
        owner.add_to_hass(hass)
        device = dr.async_get(hass).async_get_or_create(
            config_entry_id=owner.entry_id,
            identifiers={("mqtt", "valve")},
            model_id="TRV-ZBT",
            name="SONOFF",
        )
        valve = (
            er.async_get(hass)
            .async_get_or_create(
                "climate",
                "mqtt",
                "valve",
                config_entry=owner,
                device_id=device.id,
                capabilities={"hvac_modes": ["off", "auto", "heat"]},
            )
            .entity_id
        )
        hass.states.async_set(
            valve,
            "heat",
            {
                "temperature": 21.5,
                "min_temp": 5,
                "max_temp": 30,
                "target_temp_step": 0.5,
                "hvac_modes": ["off", "auto", "heat"],
            },
        )
        result = await ok(admin, "list_devices_for_category", category=category)
        assert [d["primary"]["entity_id"] for d in result["devices"]] == [valve]
        await ok(
            admin,
            "add_ha_device",
            device_id=device.id,
            primary_entity_id=valve,
            category=category,
            name="Батарея",
            room="Спальня",
        )
        await hass.async_block_till_done()
        assert entry.options[CONF_ENTITY_TYPE_OVERRIDES][valve] == category
        assert entry.runtime_data.bridge.entities[valve].category == category
        assert await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()
        bridge = entry.runtime_data.bridge
        assert set(bridge.entities) == {LAMP, valve}
        assert bridge.redefinitions[valve]["room"] == "Спальня"
        model = bridge.entities[valve].to_sber_state()["model"]
        assert model["category"] == category
        assert model["allowed_values"]["hvac_temp_set"]["integer_values"] == {
            "min": "5",
            "max": "30",
            "step": "1",
        }

    async def test_manual_orphan_and_rejected_mismatch(
        self, hass: HomeAssistant, admin: Any, entry: MockConfigEntry
    ) -> None:
        """An orphan can be selected. A declared heater and a lamp cannot pass as radiators."""
        reg = er.async_get(hass)
        orphan = reg.async_get_or_create("climate", "test_devices", "orphan").entity_id
        heater = reg.async_get_or_create("climate", "test_devices", "heater", original_device_class="heater").entity_id
        result = await ok(admin, "list_devices_for_category", category="hvac_radiator")
        assert [d["primary"]["entity_id"] for d in result["devices"]] == [orphan]
        for eid in (heater, LAMP):
            rejected = await call(
                admin,
                "add_ha_device",
                primary_entity_id=eid,
                category="hvac_radiator",
                device_id=reg.async_get(eid).device_id or eid,
                name="Батарея",
            )
            assert rejected["error"]["code"] == "primary_category_mismatch"
        assert entry.options[CONF_EXPOSED_ENTITIES] == [LAMP]
        await ok(
            admin, "add_ha_device", primary_entity_id=orphan, category="hvac_radiator", device_id=orphan, name="Батарея"
        )
        await hass.async_block_till_done()
        assert entry.runtime_data.bridge.entities[orphan].category == "hvac_radiator"

    async def test_auto_uses_registered_capabilities_before_state_and_respects_override(
        self, hass: HomeAssistant, admin: Any, entry: MockConfigEntry
    ) -> None:
        """TRV model and heating evidence must agree. Auto may never override manual AC."""
        owner = MockConfigEntry(domain="mqtt")
        owner.add_to_hass(hass)
        expected = {}
        for uid, model, modes, category in (
            ("valve", "TRV-ZBT", ["off", "heat", "auto"], "hvac_radiator"),
            ("other", "Thermostatic Radiator Valve", ["off", "heat"], "hvac_radiator"),
            ("generic", "Thermostat", ["off", "heat"], "hvac_ac"),
            ("cooling", "TRV-ZBT", ["heat", "cool"], "hvac_ac"),
            ("unknown", "TRV-ZBT", [], "hvac_ac"),
        ):
            dev = dr.async_get(hass).async_get_or_create(
                config_entry_id=owner.entry_id,
                identifiers={("mqtt", uid)},
                model=model,
                name=uid,
            )
            eid = (
                er.async_get(hass)
                .async_get_or_create(
                    "climate",
                    "mqtt",
                    uid,
                    config_entry=owner,
                    device_id=dev.id,
                    capabilities={"hvac_modes": modes},
                )
                .entity_id
            )
            expected[eid] = category
        await ok(admin, "add_entities", entity_ids=list(expected))
        await hass.async_block_till_done()
        bridge = entry.runtime_data.bridge
        assert {eid: bridge.entities[eid].category for eid in expected} == expected
        valve = next(iter(expected))
        await ok(admin, "set_override", entity_id=valve, category="hvac_ac")
        await hass.async_block_till_done()
        assert bridge.entities[valve].category == "hvac_ac"
        await ok(admin, "set_override", entity_id=valve, category="auto")
        await hass.async_block_till_done()
        assert bridge.entities[valve].category == "hvac_radiator"

    async def test_half_degree_script_example(self, hass: HomeAssistant, admin: Any, entry: MockConfigEntry) -> None:
        """Run both directions of the documented fallback via real HA scripts and relay commands."""
        from pathlib import Path

        import yaml

        example = Path(__file__).parents[2] / "docs/examples/half-degree.yaml"
        source = await hass.async_add_executor_job(example.read_text, "utf-8")
        warmer = yaml.safe_load(source)
        cooler = yaml.safe_load(source)
        cooler["alias"] = "Холоднее"
        cooler["variables"]["delta"] = -0.5
        scripts = {"warmer": warmer, "cooler": cooler}
        assert await async_setup_component(hass, "script", {"script": scripts})
        await hass.async_block_till_done()
        await ok(admin, "add_entities", entity_ids=["script.warmer", "script.cooler"])
        await hass.async_block_till_done()
        calls = async_mock_service(hass, "climate", "set_temperature")
        valve = "climate.bedroom"
        for script, state, target, step in (
            ("warmer", "heat", 21, 0.5),
            ("cooler", "heat", 21.5, 0.5),
            ("warmer", "heat", 30, 0.5),
            ("cooler", "heat", 5, 0.5),
            ("warmer", "heat", 22, 1),
            ("warmer", "heat", None, 0.5),
            ("cooler", "unavailable", 20, 0.5),
        ):
            attrs = {"temperature": target, "min_temp": 5, "max_temp": 30, "target_temp_step": step}
            hass.states.async_set(valve, state, attrs)
            command = {"key": "on_off", "value": {"type": "BOOL", "bool_value": True}}
            payload = json.dumps({"devices": {f"script.{script}": {"states": [command]}}})
            await ok(admin, "inject_sber_message", topic="commands", payload=payload)
            await hass.async_block_till_done()
        assert [(call.data["entity_id"], call.data["temperature"]) for call in calls] == [
            ([valve], 21.5),
            ([valve], 21),
        ]

    async def test_two_valves_restore_limits_and_route_only_valid_commands(
        self, hass: HomeAssistant, admin: Any, entry: MockConfigEntry
    ) -> None:
        """A missing live state must not reset limits or send a command to the other valve."""
        owner = MockConfigEntry(domain="mqtt")
        owner.add_to_hass(hass)
        valves = []
        for room, high in (("Bedroom", 30), ("Office", 28)):
            device = dr.async_get(hass).async_get_or_create(
                config_entry_id=owner.entry_id,
                identifiers={("mqtt", room)},
                model_id="TRV-ZBT",
                name=room,
            )
            valve = (
                er.async_get(hass)
                .async_get_or_create(
                    "climate",
                    "mqtt",
                    room,
                    config_entry=owner,
                    device_id=device.id,
                    capabilities={"min_temp": 5, "max_temp": high, "target_temp_step": 0.5},
                )
                .entity_id
            )
            hass.states.async_set(valve, "off", {"hvac_modes": ["heat", "off", "auto"], "temperature": 21})
            valves.append(valve)
        await ok(admin, "add_entities", entity_ids=valves)
        await hass.async_block_till_done()
        bridge = entry.runtime_data.bridge
        for valve, high in zip(valves, ("30", "28"), strict=True):
            model = bridge.entities[valve].to_sber_state()["model"]
            assert model["category"] == "hvac_radiator"
            assert model["allowed_values"]["hvac_temp_set"]["integer_values"]["max"] == high
        calls = async_mock_service(hass, "climate", "set_temperature")
        for value in (
            {"type": "INTEGER", "integer_value": "22"},
            {"type": "INTEGER", "integer_value": "21.5"},
            {"type": "FLOAT", "float_value": 22.5},
            {"type": "INTEGER", "integer_value": "29"},
            {"type": "FLOAT", "float_value": 28.5},
            {"type": "FLOAT", "float_value": 21.25},
        ):
            command = {"key": "hvac_temp_set", "value": value}
            payload = json.dumps({"devices": {valves[1]: {"states": [command]}}})
            await ok(admin, "inject_sber_message", topic="commands", payload=payload)
            await hass.async_block_till_done()
        assert [(c.data["entity_id"], c.data["temperature"]) for c in calls] == [
            (valves[1], 22),
            (valves[1], 21.5),
            (valves[1], 22.5),
        ]


async def _apply_rules(admin: Any, labels: list[str], **choices: Any) -> dict:
    rules = {"labels": labels, "parents": False, "excluded": [], "keep": [], **choices}
    preview = await ok(admin, "preview_label_rules", rules=rules)
    return await ok(admin, "save_label_rules", rules=rules, revision=preview["revision"])


async def _settle_labels(hass: HomeAssistant) -> None:
    await hass.async_block_till_done()
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=2))
    await hass.async_block_till_done()


class TestLabelExport:
    """Exercise the opt-in rule lifecycle through actual HA registries and the panel API."""

    async def test_preview_identifies_imported_channels_and_respects_exclusions(self, hass, admin, entry):
        """Show the source of a possible feedback loop without changing the saved export."""
        reg = er.async_get(hass)
        tag = lr.async_get(hass).async_create("Living room").label_id
        item = reg.async_get_or_create("switch", "sberhome", "imported")
        reg.async_update_entity(item.entity_id, labels={tag})
        rules = {"labels": [tag], "parents": False, "excluded": [], "keep": []}
        preview = await ok(admin, "preview_label_rules", rules=rules)
        assert preview["rows"][0]["platform"] == "sberhome"
        assert preview["added"] == [item.entity_id]
        rows = (await ok(admin, "list_selection"))["channels"]
        assert next(row for row in rows if row["entity_id"] == item.entity_id)["platform"] == "sberhome"
        assert entry.options[CONF_EXPOSED_ENTITIES] == [LAMP]
        await _apply_rules(admin, [tag], excluded=[item.entity_id])
        assert entry.options[CONF_EXPOSED_ENTITIES] == [LAMP]

    async def test_only_automatic_channels_follow_last_label(self, hass, admin, entry):
        reg = er.async_get(hass)
        first = lr.async_get(hass).async_create("Bridge").label_id
        second = lr.async_get(hass).async_create("Family").label_id
        reg.async_update_entity(LAMP, labels={first})
        reg.async_update_entity(PUMP, labels={first, second})
        await _settle_labels(hass)
        assert entry.options[CONF_EXPOSED_ENTITIES] == [LAMP]
        snapshot = await ok(admin, "preview_label_rules")
        assert snapshot["rules"]["labels"] == []
        assert snapshot["labels"][second] == "Family"
        bridge = entry.runtime_data.bridge
        result = await _apply_rules(admin, [first, second])
        assert result["added"] == [PUMP]
        assert entry.options[CONF_EXPOSED_ENTITIES] == [LAMP, PUMP]
        devices = {d["entity_id"]: d for d in (await ok(admin, "devices"))["devices"]}
        assert devices[PUMP]["export_labels"] == ["Bridge", "Family"]
        assert devices[LAMP]["manual"] is True
        reg.async_update_entity(PUMP, labels=set())
        reg.async_update_entity(PUMP, labels={second})
        reg.async_update_entity(LAMP, labels=set())
        await _settle_labels(hass)
        assert entry.options[CONF_EXPOSED_ENTITIES] == [LAMP, PUMP]
        assert entry.runtime_data.bridge is bridge
        reg.async_update_entity(PUMP, labels=set())
        await _settle_labels(hass)
        assert entry.options[CONF_EXPOSED_ENTITIES] == [LAMP]
        reg.async_update_entity(PUMP, labels={second})
        await _settle_labels(hass)
        assert entry.options[CONF_EXPOSED_ENTITIES] == [LAMP, PUMP]
        await _apply_rules(admin, [], keep=[PUMP])
        assert entry.options[CONF_EXPOSED_ENTITIES] == [LAMP, PUMP]
        reg.async_update_entity(PUMP, labels=set())
        await _settle_labels(hass)
        assert entry.options[CONF_EXPOSED_ENTITIES] == [LAMP, PUMP]

    async def test_room_scope_preview_and_exclusions(self, hass, admin, entry):
        tag = lr.async_get(hass).async_create("Publish").label_id
        room = ar.async_get(hass).async_create("Utility", labels={tag})
        device = er.async_get(hass).async_get(PUMP).device_id
        dr.async_get(hass).async_update_device(device, area_id=room.id)
        assert not (await _apply_rules(admin, [tag]))["added"]
        rules = {"labels": [tag], "parents": True, "excluded": [], "keep": []}
        plan = await ok(admin, "preview_label_rules", rules=rules)
        assert plan["added"] == [PUMP]
        assert entry.options[CONF_EXPOSED_ENTITIES] == [LAMP]
        ar.async_get(hass).async_update(room.id, labels=set())
        rejected = await call(admin, "save_label_rules", rules=rules, revision=plan["revision"])
        assert rejected["error"]["code"] == "selection_changed"
        assert entry.options[CONF_EXPOSED_ENTITIES] == [LAMP]
        await _apply_rules(admin, [tag], parents=True)
        ar.async_get(hass).async_update(room.id, labels={tag})
        await _settle_labels(hass)
        assert PUMP in entry.options[CONF_EXPOSED_ENTITIES]
        await ok(admin, "remove_entities", entity_ids=[PUMP])
        dr.async_get(hass).async_update_device(device, labels={tag})
        await _settle_labels(hass)
        assert PUMP not in entry.options[CONF_EXPOSED_ENTITIES]
        assert (await ok(admin, "preview_label_rules"))["rules"]["excluded"] == [PUMP]
        await _apply_rules(admin, [tag], parents=True, excluded=[])
        assert PUMP in entry.options[CONF_EXPOSED_ENTITIES]
        await ok(admin, "clear_all")
        await _settle_labels(hass)
        assert entry.options[CONF_EXPOSED_ENTITIES] == []
        assert (await ok(admin, "preview_label_rules"))["rules"]["labels"] == []

    async def test_links_and_skipped_entities(self, hass, admin, entry):
        reg = er.async_get(hass)
        tag = lr.async_get(hass).async_create("Living room").label_id
        device = reg.async_get(LAMP).device_id
        humidity = reg.async_get_or_create(
            "sensor", "test_devices", "humidity", device_id=device, original_device_class="humidity"
        )
        service = reg.async_get_or_create(
            "switch", "test_devices", "service", device_id=device, entity_category=EntityCategory.CONFIG
        )
        unknown = reg.async_get_or_create("update", "test_devices", "update", device_id=device)
        dr.async_get(hass).async_update_device(device, labels={tag})
        result = await _apply_rules(admin, [tag], parents=True)
        assert result["added"] == [LAMP_TEMP]
        assert entry.options["gate_options"][LAMP_TEMP]["temp_unit_view"] is False
        rows = {r["entity_id"]: r for r in result["rows"]}
        assert rows[humidity.entity_id]["reason"] == "linked"
        assert rows[service.entity_id]["reason"] == "config"
        assert rows[unknown.entity_id]["reason"] == "unsupported"
        assert entry.options[CONF_ENTITY_LINKS][LAMP_TEMP]["humidity"] == humidity.entity_id
        await _apply_rules(admin, [tag], parents=True, excluded=[LAMP_TEMP, humidity.entity_id])
        assert entry.options[CONF_EXPOSED_ENTITIES] == [LAMP]
        assert LAMP_TEMP not in entry.options[CONF_ENTITY_LINKS]

    async def test_reconcile_on_reload_and_cancel_when_unloaded(self, hass, admin, entry):
        tag = lr.async_get(hass).async_create("Sync").label_id
        await _apply_rules(admin, [tag])
        registry = er.async_get(hass)
        registry.async_update_entity(PUMP, labels={tag})
        await hass.async_block_till_done()
        assert await hass.config_entries.async_unload(entry.entry_id)
        await _settle_labels(hass)
        assert entry.options[CONF_EXPOSED_ENTITIES] == [LAMP]
        assert await hass.config_entries.async_setup(entry.entry_id)
        await _settle_labels(hass)
        assert entry.options[CONF_EXPOSED_ENTITIES] == [LAMP, PUMP]
        lr.async_get(hass).async_delete(tag)
        await _settle_labels(hass)
        assert entry.options[CONF_EXPOSED_ENTITIES] == [LAMP]
        assert (await ok(admin, "preview_label_rules"))["rules"]["labels"] == []

    async def test_publish_only_final_set_and_follow_rename(self, hass, admin, entry, transport):
        reg = er.async_get(hass)
        tag = lr.async_get(hass).async_create("Bridge").label_id
        await _apply_rules(admin, [tag])
        assert not transport.published
        reg.async_update_entity(PUMP, labels={tag})
        reg.async_update_entity(PUMP, labels=set())
        reg.async_update_entity(PUMP, labels={tag})
        await _settle_labels(hass)
        _fire_entity_changes_publish(hass)
        await hass.async_block_till_done()
        configs = [json.loads(data) for topic, data in transport.published if topic == CONFIG_TOPIC]
        assert len(configs) == 1
        assert {item["id"] for item in configs[0]["devices"]} == {"root", LAMP, PUMP}
        reg.async_update_entity(PUMP, new_entity_id="switch.water_pump")
        await _settle_labels(hass)
        assert entry.options[CONF_EXPOSED_ENTITIES] == [LAMP, "switch.water_pump"]
        assert PUMP not in entry.runtime_data.bridge.cloud_known_entities

    async def test_exclude_replacement_and_recheck_after_import(self, hass, admin, entry):
        reg = er.async_get(hass)
        tag = lr.async_get(hass).async_create("Bridge").label_id
        reg.async_update_entity(PUMP, labels={tag})
        await _apply_rules(admin, [tag])
        reg.async_remove(PUMP)
        hass.states.async_remove(PUMP)
        replacement = reg.async_get_or_create("switch", "test_devices", "other-pump", suggested_object_id="pump")
        assert replacement.entity_id == PUMP
        reg.async_update_entity(PUMP, labels={tag})
        await _settle_labels(hass)
        assert entry.options[CONF_EXPOSED_ENTITIES] == [LAMP]
        assert (await ok(admin, "preview_label_rules"))["rules"]["excluded"] == [PUMP]
        await ok(admin, "import", config={"exposed_entities": [PUMP]})
        assert (await ok(admin, "preview_label_rules"))["rules"]["labels"] == []
        reg.async_update_entity(PUMP, labels=set())
        await _settle_labels(hass)
        assert entry.options[CONF_EXPOSED_ENTITIES] == [PUMP]

    async def test_existing_links_are_reserved_and_no_stale_write_after_manual_edit(self, hass, admin, entry):
        reg = er.async_get(hass)
        tag = lr.async_get(hass).async_create("Manual").label_id
        reg.async_update_entity(LAMP_TEMP, labels={tag})
        reg.async_update_entity(PUMP, labels={tag})
        rules = {"labels": [tag], "parents": False, "excluded": [], "keep": []}
        plan = await ok(admin, "preview_label_rules", rules=rules)
        await ok(admin, "set_entity_links", entity_id=LAMP, links={"temperature": LAMP_TEMP})
        response = await call(admin, "save_label_rules", rules=rules, revision=plan["revision"])
        assert response["error"]["code"] == "selection_changed"
        assert entry.options[CONF_EXPOSED_ENTITIES] == [LAMP]
        result = await _apply_rules(admin, [tag])
        assert result["added"] == [PUMP]
        assert entry.options[CONF_ENTITY_LINKS][LAMP] == {"temperature": LAMP_TEMP}
        await _apply_rules(admin, [])
        assert entry.options[CONF_EXPOSED_ENTITIES] == [LAMP]
        assert entry.options[CONF_ENTITY_LINKS][LAMP] == {"temperature": LAMP_TEMP}


class TestPanelSelection:
    """Preview and commit a selection through HA's real WebSocket dispatcher."""

    async def test_labels_and_effective_areas_identify_each_new_channel(
        self, hass: HomeAssistant, admin: Any, entry: MockConfigEntry
    ) -> None:
        registry = er.async_get(hass)
        device_id = registry.async_get(PUMP).device_id
        labels = lr.async_get(hass)
        home = labels.async_create("Whole house").label_id
        accent = labels.async_create("Accent").label_id
        rooms = ar.async_get(hass)
        hall = rooms.async_create("Hall", labels={home})
        kitchen = rooms.async_create("Kitchen", labels={accent})
        dr.async_get(hass).async_update_device(device_id, area_id=hall.id, labels={home})
        registry.async_update_entity(PUMP, area_id=kitchen.id, labels={home})
        other = registry.async_get_or_create("switch", "test_devices", "other", device_id=device_id)
        service = registry.async_get_or_create(
            "switch", "test_devices", "service", device_id=device_id, entity_category=EntityCategory.CONFIG
        )
        result = await ok(admin, "list_selection")
        rows = {row["entity_id"]: row for row in result["channels"]}
        assert LAMP not in rows
        assert result["labels"] == {home: "Whole house", accent: "Accent"}
        assert rows[PUMP]["name"] == "Pump"
        assert rows[PUMP]["entity_labels"] == [home]
        assert rows[PUMP]["device_labels"] == [home]
        assert rows[PUMP]["area_labels"] == [accent]
        assert rows[PUMP]["area_id"] == kitchen.id
        assert rows[PUMP]["area"] == "Kitchen"
        assert rows[other.entity_id]["area_id"] == hall.id
        assert rows[other.entity_id]["area_labels"] == [home]
        assert rows[service.entity_id]["manual_reason"] == "config"
        assert rows[LAMP_TEMP]["telemetry"] is True
        assert entry.options[CONF_EXPOSED_ENTITIES] == [LAMP]

    async def test_linked_humidity_is_not_a_new_channel_until_unlinked(
        self, hass: HomeAssistant, admin: Any, entry: MockConfigEntry
    ) -> None:
        """A bathroom probe can expose one reading through another and have a spare channel."""
        registry = er.async_get(hass)
        device_id = registry.async_get(LAMP_TEMP).device_id
        bathroom = ar.async_get(hass).async_create("Bathroom")
        dr.async_get(hass).async_update_device(device_id, area_id=bathroom.id)
        humidity, other = [
            registry.async_get_or_create(
                "sensor",
                "test_devices",
                uid,
                device_id=device_id,
                suggested_object_id=uid,
                original_device_class="humidity",
            ).entity_id
            for uid in ("humidity", "second_humidity")
        ]
        await ok(admin, "add_entities", entity_ids=[LAMP_TEMP])
        await ok(admin, "set_entity_links", entity_id=LAMP_TEMP, links={"humidity": humidity})
        await hass.async_block_till_done()
        result = await ok(admin, "list_selection")
        assert result["kept"] == 2
        assert {r["entity_id"] for r in result["channels"] if r["area_id"] == bathroom.id} == {other}
        assert entry.runtime_data.bridge.entity_links[LAMP_TEMP] == {"humidity": humidity}
        assert entry.options[CONF_EXPOSED_ENTITIES] == [LAMP, LAMP_TEMP]

        await ok(admin, "set_entity_links", entity_id=LAMP_TEMP, links={})
        unlinked = await ok(admin, "list_selection")
        assert {r["entity_id"] for r in unlinked["channels"] if r["area_id"] == bathroom.id} == {humidity, other}

    async def test_new_link_invalidates_open_review_without_partial_export(
        self, hass: HomeAssistant, admin: Any, entry: MockConfigEntry
    ) -> None:
        rows = (await ok(admin, "list_selection"))["channels"]
        selected = {row["entity_id"]: row["revision"] for row in rows}
        assert set(selected) == {LAMP_TEMP, PUMP}
        await ok(admin, "set_entity_links", entity_id=LAMP, links={"temperature": LAMP_TEMP})

        result = await call(admin, "add_selection", selection=selected)
        assert result["error"]["code"] == "selection_changed"
        assert entry.options[CONF_EXPOSED_ENTITIES] == [LAMP]
        assert entry.options[CONF_ENTITY_LINKS] == {LAMP: {"temperature": LAMP_TEMP}}

    async def test_native_link_suggestions_include_secondary_battery_and_independent_meter_channels(
        self, hass: HomeAssistant, admin: Any
    ) -> None:
        registry = er.async_get(hass)
        probe_device = registry.async_get(LAMP_TEMP).device_id
        pump_device = registry.async_get(PUMP).device_id
        for name, kind, device_id in (
            ("humidity", "humidity", probe_device),
            ("battery", "battery", probe_device),
            ("external_power", "power", probe_device),
            ("pump_power", "power", pump_device),
            ("pump_second_power", "power", pump_device),
        ):
            registry.async_get_or_create(
                "sensor",
                "test_devices",
                name,
                suggested_object_id=name,
                device_id=device_id,
                original_device_class=kind,
                entity_category=EntityCategory.DIAGNOSTIC if kind == "battery" else None,
            )
        registry.async_get_or_create(
            "switch", "test_devices", "pump_second", suggested_object_id="pump_second", device_id=pump_device
        )
        result = await ok(admin, "list_selection")
        rows = {r["entity_id"]: r for r in result["channels"]}
        assert rows[LAMP_TEMP]["link_slots"]["humidity"]["suggested"] == "sensor.humidity"
        assert rows[LAMP_TEMP]["link_slots"]["battery"]["suggested"] == "sensor.battery"
        assert result["companions"]["sensor.battery"]["role"] == "battery"
        assert rows["switch.pump_second"]["link_slots"]["power"]["suggested"] == "sensor.pump_second_power"
        power = rows[PUMP]["link_slots"]["power"]
        assert set(power["native"]) == {"sensor.pump_power", "sensor.pump_second_power"}
        assert not power["external"]
        assert power["suggested"] is None
        assert power["suggestion_reason"] == "ambiguous"
        assert rows["switch.pump_second"]["link_slots"]["power"]["suggestion_reason"] == "channel"
        assert rows[LAMP_TEMP]["link_slots"]["humidity"]["suggestion_reason"] == "only_candidate"
        assert LAMP not in result["companions"]

    async def test_bulk_links_round_trip_with_other_devices_and_preserve_existing_links(
        self, hass: HomeAssistant, admin: Any, entry: MockConfigEntry
    ) -> None:
        registry = er.async_get(hass)
        pump = registry.async_get(PUMP).device_id
        for name, kind in (("bath_humidity", "humidity"), ("watts", "power")):
            registry.async_get_or_create(
                "sensor", "test_devices", name, suggested_object_id=name, device_id=pump, original_device_class=kind
            )
        await ok(admin, "set_entity_links", entity_id=LAMP, links={"battery": "sensor.existing"})
        await hass.async_block_till_done()
        bridge = entry.runtime_data.bridge
        result = await ok(admin, "list_selection")
        rows = {r["entity_id"]: r for r in result["channels"]}
        slot = rows[LAMP_TEMP]["link_slots"]["humidity"]
        assert slot["external"]
        assert not slot["suggested"]
        selection = {eid: rows[eid]["revision"] for eid in [LAMP_TEMP, PUMP]}
        links = {
            owner: {sensor: result["companions"][sensor]["revision"]}
            for owner, sensor in ((LAMP_TEMP, "sensor.bath_humidity"), (PUMP, "sensor.watts"))
        }
        added = await ok(admin, "add_selection", selection=selection, links=links)
        assert added["added"] == [LAMP_TEMP, PUMP]
        await hass.async_block_till_done()
        assert entry.runtime_data.bridge is bridge
        assert (
            bridge.entity_links
            == entry.options[CONF_ENTITY_LINKS]
            == {
                LAMP: {"battery": "sensor.existing"},
                LAMP_TEMP: {"humidity": "sensor.bath_humidity"},
                PUMP: {"power": "sensor.watts"},
            }
        )
        assert entry.options[CONF_EXPOSED_ENTITIES] == [LAMP, LAMP_TEMP, PUMP]
        second = await ok(admin, "add_selection", selection=selection, links=links)
        assert second["added"] == []
        remaining = await ok(admin, "list_selection")
        assert "sensor.bath_humidity" not in {row["entity_id"] for row in remaining["channels"]}
        assert "sensor.watts" not in remaining["companions"]

    @pytest.mark.parametrize(
        "conflict", ["occupied", "standalone", "disabled", "foreign_power", "same_role", "duplicate", "changed"]
    )
    async def test_invalid_bulk_links_do_not_partially_add_channels(
        self, hass: HomeAssistant, admin: Any, entry: MockConfigEntry, conflict: str
    ) -> None:
        registry = er.async_get(hass)
        device_id = registry.async_get(LAMP_TEMP).device_id
        for name, kind in (("h1", "humidity"), ("h2", "humidity"), ("power", "power"), ("t2", "temperature")):
            registry.async_get_or_create(
                "sensor",
                "test_devices",
                name,
                suggested_object_id=name,
                device_id=device_id,
                original_device_class=kind,
            )
        data = await ok(admin, "list_selection")
        primaries = {r["entity_id"]: r["revision"] for r in data["channels"]}
        selection = {eid: primaries[eid] for eid in [PUMP, LAMP_TEMP]}
        sensor = "sensor.h1"
        links = {LAMP_TEMP: {sensor: data["companions"][sensor]["revision"]}}
        if conflict == "occupied":
            await ok(admin, "set_entity_links", entity_id=LAMP, links={"humidity": sensor})
        elif conflict == "standalone":
            selection[sensor] = primaries[sensor]
        elif conflict == "disabled":
            registry.async_update_entity(sensor, disabled_by=er.RegistryEntryDisabler.USER)
        elif conflict == "foreign_power":
            links[PUMP] = {"sensor.power": data["companions"]["sensor.power"]["revision"]}
        elif conflict == "same_role":
            links[LAMP_TEMP]["sensor.h2"] = data["companions"]["sensor.h2"]["revision"]
        elif conflict == "duplicate":
            selection["sensor.t2"] = primaries["sensor.t2"]
            links["sensor.t2"] = links[LAMP_TEMP]
        else:
            links[LAMP_TEMP][sensor] = "0" * 64
        before = dict(entry.options)
        result = await call(admin, "add_selection", selection=selection, links=links)
        assert result["error"]["code"] == "selection_changed"
        assert dict(entry.options) == before

    async def test_linked_reading_cannot_be_promoted_by_a_second_wizard(
        self, hass: HomeAssistant, admin: Any, entry: MockConfigEntry
    ) -> None:
        await ok(admin, "set_entity_links", entity_id=LAMP, links={"temperature": LAMP_TEMP})
        groups = await ok(admin, "list_devices_for_category", category="sensor_temp")
        group = next(d for d in groups["devices"] if d["primary"]["entity_id"] == LAMP_TEMP)
        assert group["already_exposed"]
        assert group["primary"]["already_exposed"]

        stale = await call(
            admin, "add_ha_device", primary_entity_id=LAMP_TEMP, device_id=group["device_id"], category="sensor_temp"
        )
        assert stale["error"]["code"] == "primary_unavailable"
        legacy = await call(admin, "add_entities", entity_ids=[LAMP_TEMP, PUMP])
        assert legacy["error"]["code"] == "primary_unavailable"
        assert entry.options[CONF_EXPOSED_ENTITIES] == [LAMP]
        assert entry.options[CONF_ENTITY_LINKS] == {LAMP: {"temperature": LAMP_TEMP}}

    async def test_confirmation_merges_with_live_export_without_reloading(
        self, hass: HomeAssistant, admin: Any, entry: MockConfigEntry
    ) -> None:
        bridge = entry.runtime_data.bridge
        snapshot = await ok(admin, "list_selection")
        changes = {row["entity_id"]: row["revision"] for row in snapshot["channels"]}
        await ok(admin, "add_entities", entity_ids=[LAMP_TEMP])
        assert await ok(admin, "add_selection", selection=changes) == {"added": [PUMP], "total": 3}
        await hass.async_block_till_done()
        assert entry.runtime_data.bridge is bridge
        assert entry.options[CONF_EXPOSED_ENTITIES] == [LAMP, LAMP_TEMP, PUMP]
        assert set(bridge.entities) == {LAMP, PUMP, LAMP_TEMP}
        assert await ok(admin, "add_selection", selection=changes) == {"added": [], "total": 3}

    @pytest.mark.parametrize("change", ["device_label", "replacement", "disabled", "room"])
    async def test_one_stale_channel_blocks_whole_submission(
        self, hass: HomeAssistant, admin: Any, entry: MockConfigEntry, change: str
    ) -> None:
        registry = er.async_get(hass)
        device_id = registry.async_get(PUMP).device_id
        selection = {row["entity_id"]: row["revision"] for row in (await ok(admin, "list_selection"))["channels"]}
        assert set(selection) == {PUMP, LAMP_TEMP}
        if change == "device_label":
            dr.async_get(hass).async_update_device(device_id, labels={"changed"})
        elif change == "replacement":
            registry.async_remove(PUMP)
            hass.states.async_remove(PUMP)
            registry.async_get_or_create(
                "switch", "test_devices", "new", device_id=device_id, suggested_object_id="pump"
            )
            assert registry.async_get(PUMP).unique_id == "new"
        elif change == "room":
            registry.async_update_entity(PUMP, area_id=ar.async_get(hass).async_create("Kitchen").id)
        else:
            registry.async_update_entity(PUMP, disabled_by=er.RegistryEntryDisabler.USER)

        result = await call(admin, "add_selection", selection=selection)
        assert result["error"]["code"] == "selection_changed"
        assert entry.options[CONF_EXPOSED_ENTITIES] == [LAMP]


class TestEntitiesModule:
    """``entities.py`` — add / remove / override / clear.

    Each test asserts the *running* bridge as well as ``entry.options``:
    the options are written before the hot apply, so a handler that
    persisted the change but skipped applying it would answer
    ``success`` while the bridge kept publishing the old device set.
    """

    async def test_new_temperature_sensor_omits_display_scale(self, hass, admin, entry):
        """New sensors do not advertise a switchable display unless explicitly enabled."""
        await ok(admin, "add_entities", entity_ids=[LAMP_TEMP])
        await hass.async_block_till_done()
        assert entry.options["gate_options"][LAMP_TEMP]["temp_unit_view"] is False
        sensor = entry.runtime_data.bridge.entities[LAMP_TEMP]
        assert "temp_unit_view" not in sensor.get_final_features_list()
        await ok(admin, "update_entity_options", entity_id=LAMP_TEMP, options={"temp_unit_view": True})
        await ok(admin, "add_entities", entity_ids=[LAMP_TEMP, PUMP])
        assert entry.options["gate_options"][LAMP_TEMP]["temp_unit_view"] is True

    async def test_add_entities_extends_exposed_list(
        self, hass: HomeAssistant, admin: Any, entry: MockConfigEntry
    ) -> None:
        result = await ok(admin, "add_entities", entity_ids=[PUMP])
        await hass.async_block_till_done()

        assert result == {"added": [PUMP], "total": 2}
        assert entry.options[CONF_EXPOSED_ENTITIES] == [LAMP, PUMP]
        assert entry.state is ConfigEntryState.LOADED
        bridge = entry.runtime_data.bridge
        assert bridge.enabled_entity_ids == [LAMP, PUMP], "reload skipped — bridge still exposes the old set"
        assert set(bridge.entities) == {LAMP, PUMP}

    async def test_remove_entities_shrinks_exposed_list(
        self, hass: HomeAssistant, admin: Any, entry: MockConfigEntry
    ) -> None:
        result = await ok(admin, "remove_entities", entity_ids=[LAMP])
        await hass.async_block_till_done()

        assert result == {"removed": 1, "total": 0}
        assert entry.options[CONF_EXPOSED_ENTITIES] == []
        assert entry.state is ConfigEntryState.LOADED
        assert entry.runtime_data.bridge.enabled_entity_ids == []
        assert entry.runtime_data.bridge.entities == {}

    async def test_set_override_writes_and_auto_clears(
        self, hass: HomeAssistant, admin: Any, entry: MockConfigEntry
    ) -> None:
        await ok(admin, "set_override", entity_id=LAMP, category="led_strip")
        await hass.async_block_till_done()
        assert entry.options[CONF_ENTITY_TYPE_OVERRIDES][LAMP] == "led_strip"
        assert entry.state is ConfigEntryState.LOADED
        assert entry.runtime_data.bridge.entities[LAMP].category == "led_strip"

        await ok(admin, "set_override", entity_id=LAMP, category="auto")
        await hass.async_block_till_done()
        assert LAMP not in entry.options[CONF_ENTITY_TYPE_OVERRIDES]
        assert entry.state is ConfigEntryState.LOADED
        assert entry.runtime_data.bridge.entities[LAMP].category == "light"

    async def test_clear_all_empties_everything(self, hass: HomeAssistant, admin: Any, entry: MockConfigEntry) -> None:
        result = await ok(admin, "clear_all")
        await hass.async_block_till_done()

        assert result == {"removed": 1}
        assert entry.options[CONF_EXPOSED_ENTITIES] == []
        assert entry.state is ConfigEntryState.LOADED
        assert entry.runtime_data.bridge.enabled_entity_ids == []


class TestLinksModule:
    """``links.py`` — manual and automatic sensor linking."""

    async def test_set_entity_links_persists_role_mapping(
        self, hass: HomeAssistant, admin: Any, entry: MockConfigEntry
    ) -> None:
        result = await ok(admin, "set_entity_links", entity_id=LAMP, links={"temperature": LAMP_TEMP})
        await hass.async_block_till_done()

        assert result["success"] is True
        assert entry.options[CONF_ENTITY_LINKS][LAMP] == {"temperature": LAMP_TEMP}
        assert entry.state is ConfigEntryState.LOADED
        bridge = entry.runtime_data.bridge
        assert bridge.entity_links[LAMP] == {"temperature": LAMP_TEMP}, "reload skipped — bridge has no link"
        assert LAMP_TEMP in bridge.linked_entity_ids

    async def test_set_entity_links_rejects_unexposed_primary(self, admin: Any) -> None:
        response = await call(admin, "set_entity_links", entity_id=PUMP, links={"temperature": LAMP_TEMP})
        assert response["error"]["code"] == "not_exposed"

    async def test_auto_link_all_ignores_roles_the_category_does_not_accept(
        self, hass: HomeAssistant, admin: Any, entry: MockConfigEntry
    ) -> None:
        """``sensor.lamp_temp`` shares the device but ``light`` has no temp role.

        ``LightEntity.LINKABLE_ROLES`` is ``SENSOR_LINK_ROLES`` (battery /
        battery_low / signal), so a same-device temperature sensor must
        *not* be linked.  Exact numbers, not ``isinstance(int)``: a
        matcher regression that links "any sibling sensor" fails here.
        """
        result = await ok(admin, "auto_link_all")
        await hass.async_block_till_done()

        assert result == {"linked_count": 0, "devices_affected": 0}
        assert entry.options.get(CONF_ENTITY_LINKS, {}) == {}

    async def test_auto_link_all_links_an_accepted_role_and_is_idempotent(
        self, hass: HomeAssistant, admin: Any, entry: MockConfigEntry
    ) -> None:
        """A battery sibling *is* an accepted role — linked once, then never again."""
        entity_reg = er.async_get(hass)
        lamp_entry = entity_reg.async_get(LAMP)
        battery = entity_reg.async_get_or_create(
            "sensor",
            "test_devices",
            "lamp-battery-uid",
            suggested_object_id="lamp_battery",
            device_id=lamp_entry.device_id,
            original_device_class="battery",
        ).entity_id

        result = await ok(admin, "auto_link_all")
        await hass.async_block_till_done()

        assert result == {"linked_count": 1, "devices_affected": 1}
        assert entry.options[CONF_ENTITY_LINKS] == {LAMP: {"battery": battery}}
        assert entry.state is ConfigEntryState.LOADED
        assert entry.runtime_data.bridge.entity_links == {LAMP: {"battery": battery}}

        assert await ok(admin, "auto_link_all") == {"linked_count": 0, "devices_affected": 1}

    async def test_set_entity_links_refuses_to_link_a_primary_or_the_entity_itself(
        self, hass: HomeAssistant, admin: Any, entry: MockConfigEntry
    ) -> None:
        """A device that has links cannot become someone's sensor, nor can a device link itself."""
        await ok(admin, "add_entities", entity_ids=[PUMP])
        await ok(admin, "set_entity_links", entity_id=LAMP, links={"temperature": LAMP_TEMP})
        await hass.async_block_till_done()

        circular = await call(admin, "set_entity_links", entity_id=PUMP, links={"temperature": LAMP})
        itself = await call(admin, "set_entity_links", entity_id=PUMP, links={"temperature": PUMP})

        assert circular["error"]["code"] == "circular_link"
        assert itself["error"]["code"] == "self_link"
        assert entry.options[CONF_ENTITY_LINKS] == {LAMP: {"temperature": LAMP_TEMP}}

    async def test_set_entity_links_with_no_links_unlinks_the_device(
        self, hass: HomeAssistant, admin: Any, entry: MockConfigEntry
    ) -> None:
        await ok(admin, "set_entity_links", entity_id=LAMP, links={"temperature": LAMP_TEMP})
        await hass.async_block_till_done()

        result = await ok(admin, "set_entity_links", entity_id=LAMP, links={})
        await hass.async_block_till_done()

        assert result == {"success": True, "links": {}}
        assert entry.options[CONF_ENTITY_LINKS] == {}
        assert entry.runtime_data.bridge.entity_links == {}

    async def test_auto_link_all_skips_devices_it_cannot_link(
        self, hass: HomeAssistant, admin: Any, entry: MockConfigEntry
    ) -> None:
        """No HA device, or a category that accepts no sensors: nothing is linked.

        Both get a battery sensor they could otherwise pick up — the device-less
        switch through nothing at all, the scenario button through its device.
        """
        entity_reg = er.async_get(hass)
        lamp_device_id = entity_reg.async_get(LAMP).device_id
        entity_reg.async_get_or_create("switch", "test_devices", "loose", suggested_object_id="loose")
        entity_reg.async_get_or_create(
            "input_boolean", "test_devices", "scene", suggested_object_id="scene", device_id=lamp_device_id
        )
        hass.states.async_set("switch.loose", "off")
        hass.states.async_set("input_boolean.scene", "off")
        await ok(admin, "remove_entities", entity_ids=[LAMP])
        await ok(admin, "add_entities", entity_ids=["switch.loose", "input_boolean.scene"])
        await hass.async_block_till_done()
        entity_reg.async_get_or_create(
            "sensor",
            "test_devices",
            "lamp-battery-uid",
            suggested_object_id="lamp_battery",
            device_id=lamp_device_id,
            original_device_class="battery",
        )
        assert set(entry.runtime_data.bridge.entities) == {"switch.loose", "input_boolean.scene"}

        result = await ok(admin, "auto_link_all")

        assert result == {"linked_count": 0, "devices_affected": 0}
        assert entry.options.get(CONF_ENTITY_LINKS, {}) == {}


class TestSettingsModule:
    """``settings.py`` — get / update."""

    async def test_get_settings_exposes_defaults(self, admin: Any) -> None:
        result = await ok(admin, "get_settings")
        assert "debounce_delay" in result["settings"]
        assert result["defaults"]["debounce_delay"] == pytest.approx(result["settings"]["debounce_delay"])

    async def test_get_settings_exposes_the_limits_it_enforces(self, admin: Any) -> None:
        """The panel draws its inputs from these, so they must be the real ones.

        The panel used to hard-code narrower bounds (``message_log_size`` up
        to 500 against 10 000 accepted here), so a value saved through import
        or options showed up as invalid in the settings form.
        """
        limits = (await ok(admin, "get_settings"))["limits"]
        assert limits["message_log_size"] == {"min": 1, "max": 10_000}
        assert limits["debounce_delay"] == {"min": 0, "max": 60}
        assert "sber_verify_ssl" not in limits, "toggles have no numeric bounds"
        for key, bounds in limits.items():
            ok_low = await call(admin, "update_settings", settings={key: bounds["min"]})
            too_high = await call(admin, "update_settings", settings={key: bounds["max"] + 1})
            assert ok_low["success"], key
            assert too_high["error"]["code"] == "invalid_settings", key

    async def test_update_settings_persists_valid_values(self, admin: Any, entry: MockConfigEntry) -> None:
        result = await ok(admin, "update_settings", settings={"debounce_delay": 0.75})
        assert result == {"success": True}
        assert entry.options["debounce_delay"] == pytest.approx(0.75)

    async def test_update_settings_rejects_poisoned_value(self, admin: Any, entry: MockConfigEntry) -> None:
        """Type-valid ``dict`` passes the WS schema; the value schema stops it."""
        response = await call(admin, "update_settings", settings={"debounce_delay": "abc"})
        assert response["error"]["code"] == "invalid_settings"
        assert "debounce_delay" not in entry.options


class TestIoExportModule:
    """``io_export.py`` — export / import."""

    async def test_export_round_trips_through_import(
        self, hass: HomeAssistant, admin: Any, entry: MockConfigEntry
    ) -> None:
        exported = await ok(admin, "export")
        assert exported["exposed_entities"] == [LAMP]

        exported["exposed_entities"] = [LAMP, PUMP]
        result = await ok(admin, "import", config=exported)
        await hass.async_block_till_done()

        assert result == {"success": True}
        assert entry.options[CONF_EXPOSED_ENTITIES] == [LAMP, PUMP]
        assert entry.state is ConfigEntryState.LOADED
        assert entry.runtime_data.bridge.enabled_entity_ids == [LAMP, PUMP], "reload skipped — import not applied"

    async def test_import_rejects_structurally_broken_config(self, admin: Any, entry: MockConfigEntry) -> None:
        response = await call(admin, "import", config={"entity_links": [LAMP]})
        assert response["error"]["code"] == "invalid_config"
        assert entry.options[CONF_EXPOSED_ENTITIES] == [LAMP]

    async def test_update_redefinitions_of_an_entity_the_bridge_does_not_have(
        self, admin: Any, entry: MockConfigEntry
    ) -> None:
        response = await call(admin, "update_redefinitions", entity_id=PUMP, name="Насос")

        assert response["error"]["code"] == "not_found"
        assert PUMP not in entry.runtime_data.bridge.redefinitions

    async def test_update_redefinitions_reports_a_republish_that_did_not_reach_sber(
        self, admin: Any, entry: MockConfigEntry, transport: RecordingTransport, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Connected, but the broker drops the publish: the panel gets an error, not a success.

        Regression: the publisher reports the failure by returning ``False``,
        so the "publish failed" branch never fired and the panel showed the
        rename as done while Sber kept the old name.  The rename itself is
        kept — saving again only has to republish.
        """

        async def broken_publish(topic: str, payload: str | bytes) -> None:
            raise aiomqtt.MqttError("connection lost")

        monkeypatch.setattr(transport, "publish", broken_publish)
        bridge = entry.runtime_data.bridge

        response = await call(admin, "update_redefinitions", entity_id=LAMP, name="Люстра")

        assert response["success"] is False
        assert response["error"]["code"] == "publish_failed"
        assert bridge.stats["publish_errors"] == 1
        assert bridge.redefinitions[LAMP] == {"name": "Люстра"}

    async def test_update_redefinitions_while_offline_is_saved_for_the_reconnect(
        self, admin: Any, entry: MockConfigEntry
    ) -> None:
        """No session: nothing to publish now, the reconnect sends the full list — no error."""
        assert entry.runtime_data.bridge.is_connected is False

        result = await ok(admin, "update_redefinitions", entity_id=LAMP, name="Люстра")

        assert result == {"entity_id": LAMP, "redefinitions": {"name": "Люстра"}}


class TestRawModule:
    """``raw.py`` — payload inspection + direct publish."""

    async def test_raw_config_returns_parsable_sber_payload(self, admin: Any) -> None:
        result = await ok(admin, "raw_config")
        payload = json.loads(result["payload"])
        assert any(device["id"] == LAMP for device in payload["devices"])

    @pytest.mark.parametrize("auto_parent", [True, False])
    async def test_raw_config_preview_matches_what_is_published(
        self,
        hass: HomeAssistant,
        admin: Any,
        entry: MockConfigEntry,
        transport: RecordingTransport,
        auto_parent: bool,
    ) -> None:
        """The DevTools preview must be byte-identical to the published config.

        Regression guard for issue #44: ``ws_raw_config`` called the payload
        builder without ``auto_parent_id`` / ``default_home`` / ``default_room``
        and silently inherited the builder's defaults, so the preview always
        showed ``parent_id: "root"`` however the user set the toggle.  The
        reporter concluded the setting "is not applied to the config" — the
        publish was in fact correct, only the preview lied.

        Parametrised over both toggle states so a preview that hardcodes
        either answer fails.
        """
        hass.config_entries.async_update_entry(entry, options={**entry.options, CONF_HUB_AUTO_PARENT: auto_parent})
        await hass.async_block_till_done()

        preview = json.loads((await ok(admin, "raw_config"))["payload"])

        transport.published.clear()
        await ok(admin, "republish")
        await hass.async_block_till_done()
        config_topic = f"{SBER_TOPIC_PREFIX}/test/up/config"
        sent = [json.loads(body) for topic, body in transport.published if topic == config_topic]
        assert sent, "republish did not publish a config payload"

        assert preview == sent[-1], "DevTools preview diverged from the published config"

        lamp = next(d for d in preview["devices"] if d["id"] == LAMP)
        assert ("parent_id" in lamp) is auto_parent, (
            f"parent_id must follow hub_auto_parent_id={auto_parent}, got {lamp.get('parent_id', 'absent')!r}"
        )

    async def test_raw_states_returns_parsable_payload(self, admin: Any) -> None:
        result = await ok(admin, "raw_states")
        assert LAMP in json.loads(result["payload"])["devices"]

    async def test_incomplete_raw_config_cannot_erase_the_home(self, admin: Any, transport: RecordingTransport) -> None:
        payload = json.loads((await ok(admin, "raw_config"))["payload"])
        for rows in ([], payload["devices"][:1], payload["devices"] * 2):
            response = await call(admin, "send_raw_config", payload=json.dumps({"devices": rows}))
            assert response["error"]["code"] == "invalid_config"
        assert not transport.published

    async def test_send_raw_config_publishes_to_the_broker(self, admin: Any, transport: RecordingTransport) -> None:
        result = await ok(admin, "send_raw_config", payload=(await ok(admin, "raw_config"))["payload"])
        assert result == {"success": True}
        assert [topic for topic, _ in transport.published] == [f"{SBER_TOPIC_PREFIX}/test/up/config"]

    async def test_failed_raw_publish_is_counted_once(
        self, admin: Any, entry: MockConfigEntry, transport: RecordingTransport, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A transport failure is one publish error in the stats, not two."""

        async def _broken(topic: str, payload: str | bytes) -> None:
            raise aiomqtt.MqttError("broken pipe")

        monkeypatch.setattr(transport, "publish", _broken)
        before = entry.runtime_data.bridge.stats["publish_errors"]

        response = await call(admin, "send_raw_config", payload=(await ok(admin, "raw_config"))["payload"])

        assert response["error"]["code"] == "publish_failed"
        assert entry.runtime_data.bridge.stats["publish_errors"] == before + 1

    async def test_send_raw_state_rejects_non_json_before_publishing(
        self, admin: Any, transport: RecordingTransport
    ) -> None:
        response = await call(admin, "send_raw_state", payload="definitely not json")
        assert response["error"]["code"] == "invalid_json"
        assert transport.published == []


class TestLogModule:
    """``log.py`` — message log + live subscription."""

    async def test_message_log_and_clear(self, admin: Any, transport: RecordingTransport) -> None:
        await ok(admin, "send_raw_config", payload=(await ok(admin, "raw_config"))["payload"])
        messages = (await ok(admin, "message_log"))["messages"]
        assert [message["direction"] for message in messages] == ["out"]

        assert await ok(admin, "clear_message_log") == {"success": True}
        assert (await ok(admin, "message_log"))["messages"] == []

    async def test_subscribe_messages_streams_new_traffic(self, admin: Any, transport: RecordingTransport) -> None:
        """The subscription pushes a snapshot first, then live traffic."""
        await admin.send_json_auto_id({"type": f"{SBER_PREFIX}subscribe_messages"})
        subscribed = await admin.receive_json()
        assert subscribed["type"] == "result"
        assert subscribed["success"] is True

        snapshot_event = await admin.receive_json()
        assert snapshot_event["type"] == "event"
        assert snapshot_event["event"]["snapshot"] == []

        payload = (await ok(admin, "raw_config"))["payload"]
        await admin.send_json_auto_id({"type": f"{SBER_PREFIX}send_raw_config", "payload": payload})
        frames = [await admin.receive_json() for _ in range(2)]
        streamed = [frame for frame in frames if frame["type"] == "event"]
        assert [frame["event"]["message"]["direction"] for frame in streamed] == ["out"]


class TestCommandSchema:
    """``command_schema`` feeds the DevTools command builder."""

    async def test_lamp_schema(self, admin: Any) -> None:
        result = await ok(admin, "command_schema", entity_id=LAMP)
        keys = {f["key"] for f in result["features"]}
        assert {"on_off", "light_brightness"} <= keys
        assert "online" not in keys

    async def test_unknown_entity(self, admin: Any) -> None:
        response = await call(admin, "command_schema", entity_id="light.nope")
        assert response["error"]["code"] == "entity_not_found"


class TestReplayModule:
    """``replay.py`` — inject a Sber command as if the broker sent it."""

    async def test_inject_dispatches_a_real_ha_service_call(self, hass: HomeAssistant, admin: Any) -> None:
        calls = async_mock_service(hass, "light", "turn_on")
        result = await ok(admin, "inject_sber_message", topic="commands", payload=_command_payload())
        await hass.async_block_till_done()

        assert result["handled"] is True
        assert result["topic"].endswith("/down/commands")
        assert [c.data["entity_id"] for c in calls] == [LAMP]

    async def test_inject_unknown_topic_is_reported_unhandled(self, hass: HomeAssistant, admin: Any) -> None:
        calls = async_mock_service(hass, "light", "turn_on")
        result = await ok(admin, "inject_sber_message", topic="typo", payload="{}")
        await hass.async_block_till_done()

        assert result["handled"] is False
        assert calls == []


class TestTracesModule:
    """``traces.py`` — the correlation timeline behind the DevTools tab."""

    async def test_traces_capture_an_injected_command(self, hass: HomeAssistant, admin: Any) -> None:
        """A real command produces a trace that ``traces`` / ``trace`` return."""
        async_mock_service(hass, "light", "turn_on")
        assert await ok(admin, "traces") == {"traces": []}

        await ok(admin, "inject_sber_message", topic="commands", payload=_command_payload())
        await hass.async_block_till_done()

        traces = (await ok(admin, "traces"))["traces"]
        assert len(traces) == 1, traces
        assert LAMP in traces[0]["entity_ids"]

        single = await ok(admin, "trace", trace_id=traces[0]["trace_id"])
        assert single["trace"]["trace_id"] == traces[0]["trace_id"]

        assert await ok(admin, "clear_traces") == {"success": True}
        assert await ok(admin, "traces") == {"traces": []}

    async def test_traces_honour_include_active_false(self, admin: Any, entry: MockConfigEntry) -> None:
        """``include_active=False`` is forwarded to the collector, not ignored.

        One still-open trace and one closed trace exist, so the flag
        changes the answer: hard-coding either value fails.
        """
        collector = entry.runtime_data.bridge.trace_collector
        collector.begin(trace_id="closed-one", trigger="sber_command", entity_ids=[LAMP])
        collector.close("closed-one")
        collector.begin(trace_id="open-one", trigger="sber_command", entity_ids=[LAMP])

        with_active = {t["trace_id"] for t in (await ok(admin, "traces", include_active=True))["traces"]}
        without_active = {t["trace_id"] for t in (await ok(admin, "traces", include_active=False))["traces"]}

        assert with_active == {"closed-one", "open-one"}
        assert without_active == {"closed-one"}
        # The default must keep active traces (the panel relies on it).
        assert {t["trace_id"] for t in (await ok(admin, "traces"))["traces"]} == with_active

    async def test_trace_unknown_id_is_reported(self, admin: Any) -> None:
        response = await call(admin, "trace", trace_id="does-not-exist")
        assert response["error"]["code"] == "trace_not_found"


class TestDiffsModule:
    """``diffs.py`` — the state-payload diff ring buffer."""

    async def test_state_diffs_list_and_clear(self, hass: HomeAssistant, admin: Any) -> None:
        assert await ok(admin, "state_diffs") == {"diffs": []}

        bridge = hass.config_entries.async_entries(DOMAIN)[0].runtime_data.bridge
        bridge.diff_collector.update(LAMP, [{"key": "on_off", "value": {"bool_value": False}}])
        bridge.diff_collector.update(LAMP, [{"key": "on_off", "value": {"bool_value": True}}])

        diffs = (await ok(admin, "state_diffs"))["diffs"]
        assert [d["entity_id"] for d in diffs] == [LAMP]

        assert await ok(admin, "clear_state_diffs") == {"success": True}
        assert await ok(admin, "state_diffs") == {"diffs": []}


class TestValidationModule:
    """``validation.py`` — Sber schema-validation issues."""

    async def test_validation_issues_snapshot_and_clear(self, hass: HomeAssistant, admin: Any) -> None:
        result = await ok(admin, "validation_issues")
        assert result == {"recent": [], "by_entity": {}}

        bridge = hass.config_entries.async_entries(DOMAIN)[0].runtime_data.bridge
        from custom_components.sber_mqtt_bridge.schema_validator import validate_publish

        issues = validate_publish(entity_id=LAMP, category="light", states=[], declared_features=["on_off"])
        assert issues, "fixture precondition: a light publishing no states must be invalid"
        bridge.validation_collector.record(LAMP, issues)

        snapshot = await ok(admin, "validation_issues")
        assert [i["entity_id"] for i in snapshot["recent"]] == [LAMP] * len(issues)
        assert LAMP in snapshot["by_entity"]

        assert await ok(admin, "clear_validation_issues") == {"success": True}
        assert await ok(admin, "validation_issues") == {"recent": [], "by_entity": {}}


class TestDiagnoseModule:
    """``diagnose.py`` — the per-entity "why isn't it working?" advisor."""

    async def test_diagnose_reports_an_exposed_entity(self, admin: Any) -> None:
        report = (await ok(admin, "diagnose_entity", entity_id=LAMP))["report"]

        assert report["entity_id"] == LAMP
        assert report["summary"]["known_to_bridge"] is True
        assert report["summary"]["enabled"] is True
        assert report["summary"]["category"] == "light"
        assert report["summary"]["acknowledged_by_sber"] is False
        assert "never_acknowledged" in {finding["code"] for finding in report["findings"]}

    async def test_diagnose_flags_an_entity_the_bridge_never_loaded(self, admin: Any) -> None:
        report = (await ok(admin, "diagnose_entity", entity_id=PUMP))["report"]

        assert report["verdict"] == "broken"
        assert report["summary"]["known_to_bridge"] is False
        assert "not_known_to_bridge" in {finding["code"] for finding in report["findings"]}


# ---------------------------------------------------------------------------
# (b) Invalid payloads — rejected by the schema, no side effects
# ---------------------------------------------------------------------------


INVALID_PAYLOADS: list[tuple[str, dict[str, Any], str]] = [
    ("status", {"unexpected": 1}, "extra key on a schema-less command"),
    ("devices", {"limit": 5}, "extra key"),
    ("device_detail", {}, "missing required entity_id"),
    ("device_detail", {"entity_id": "not an entity id"}, "malformed entity_id"),
    ("list_categories", {"group": "lighting"}, "extra key"),
    ("add_selection", {"selection": {}}, "empty selection"),
    ("add_selection", {"selection": {PUMP: "bad"}}, "invalid revision"),
    ("list_devices_for_category", {}, "missing required category"),
    ("list_devices_for_category", {"category": "no_such_category"}, "category outside vol.In"),
    ("add_ha_device", {"device_id": "dev", "primary_entity_id": PUMP}, "missing required category"),
    (
        "add_ha_device",
        {"device_id": "dev", "primary_entity_id": "pump", "category": "relay"},
        "primary_entity_id is not domain.object_id",
    ),
    (
        "add_ha_device",
        {"device_id": "dev", "primary_entity_id": PUMP, "category": "not_a_category"},
        "category outside vol.In",
    ),
    ("suggest_links", {}, "missing required entity_id"),
    ("add_entities", {}, "missing required entity_ids"),
    ("add_entities", {"entity_ids": []}, "empty list violates Length(min=1)"),
    ("add_entities", {"entity_ids": ["not an entity id"]}, "malformed entity_id in list"),
    ("remove_entities", {"entity_ids": []}, "empty list violates Length(min=1)"),
    ("set_override", {"entity_id": LAMP}, "missing required category"),
    ("set_override", {"entity_id": LAMP, "category": "no_such_category"}, "category outside vol.In"),
    ("clear_all", {"confirm": True}, "extra key"),
    ("set_entity_links", {"entity_id": LAMP}, "missing required links"),
    ("set_entity_links", {"entity_id": LAMP, "links": {"temperature": "bad id"}}, "link value not an entity_id"),
    ("set_entity_links", {"entity_id": LAMP, "links": LAMP_TEMP}, "links is not a mapping"),
    ("auto_link_all", {"dry_run": True}, "extra key"),
    ("export", {"format": "json"}, "extra key"),
    ("import", {}, "missing required config"),
    ("import", {"config": "not a dict"}, "config is not a mapping"),
    ("update_redefinitions", {}, "missing required entity_id"),
    ("update_redefinitions", {"entity_id": LAMP, "name": 42}, "name is not a string"),
    ("raw_config", {"pretty": True}, "extra key"),
    ("send_raw_config", {}, "missing required payload"),
    ("send_raw_config", {"payload": {"devices": []}}, "payload is a dict, not a string"),
    ("send_raw_state", {"payload": ["a"]}, "payload is a list, not a string"),
    ("message_log", {"limit": 10}, "extra key"),
    ("clear_message_log", {"older_than": 1}, "extra key"),
    ("subscribe_messages", {"filter": "out"}, "extra key"),
    ("inject_sber_message", {"topic": "commands"}, "missing required payload"),
    (
        "inject_sber_message",
        {"topic": "commands", "payload": _command_payload(), "mark_replay": "yes"},
        "mark_replay is not a bool",
    ),
    ("replay_message", {"payload": "{}"}, "missing required topic"),
    ("get_settings", {"section": "mqtt"}, "extra key"),
    ("update_settings", {}, "missing required settings"),
    ("update_settings", {"settings": 5}, "settings is not a mapping"),
    ("publish_one_status", {}, "missing required entity_id"),
    ("related_sensors", {"entity_id": "lamp"}, "malformed entity_id"),
    ("traces", {"include_active": "yes"}, "include_active is not a bool"),
    ("trace", {}, "missing required trace_id"),
    ("trace", {"trace_id": 7}, "trace_id is not a string"),
    ("state_diffs", {"entity_id": LAMP}, "extra key"),
    ("validation_issues", {"severity": "error"}, "extra key"),
    ("diagnose_entity", {}, "missing required entity_id"),
    ("diagnose_entity", {"entity_id": "lamp"}, "malformed entity_id"),
]
"""``(command, payload, why-it-must-fail)`` triples for schema rejection.

Every entry is a payload the *handler* would happily act on (or crash
on) if the schema were removed or loosened — which is exactly the
regression this table exists to catch."""


@pytest.mark.parametrize(("command", "payload", "reason"), INVALID_PAYLOADS, ids=lambda value: str(value)[:40])
async def test_invalid_payload_is_rejected_without_side_effects(
    hass: HomeAssistant,
    admin: Any,
    snapshot: Callable[[], SideEffects],
    command: str,
    payload: dict[str, Any],
    reason: str,
) -> None:
    """Schema violations never reach the handler.

    ``invalid_format`` is asserted specifically: if the schema were
    dropped, the handler would run and answer either with a success, a
    domain-specific error code, or ``unknown_error`` from a ``KeyError``
    — all three fail here.
    """
    before = snapshot()

    response = await call(admin, command, **payload)
    await hass.async_block_till_done()

    assert response["success"] is False, f"{command} accepted invalid payload ({reason})"
    assert response["error"]["code"] == "invalid_format", f"{command}: {reason} — not a schema rejection"
    snapshot().assert_same_as(before, f"{command} ({reason})")


# ---------------------------------------------------------------------------
# (c) Non-admin access — rejected for every registered command
# ---------------------------------------------------------------------------


VALID_PAYLOADS: dict[str, dict[str, Any]] = {
    "device_detail": {"entity_id": LAMP},
    "publish_one_status": {"entity_id": LAMP},
    "related_sensors": {"entity_id": LAMP},
    "list_devices_for_category": {"category": "light"},
    "add_ha_device": {"device_id": "dev", "primary_entity_id": PUMP, "category": "relay"},
    "suggest_links": {"entity_id": LAMP},
    "add_entities": {"entity_ids": [PUMP]},
    "add_selection": {"selection": {PUMP: "0" * 64}},
    "save_label_rules": {"rules": {"labels": [], "parents": False, "excluded": [], "keep": []}, "revision": "0" * 64},
    "remove_entities": {"entity_ids": [LAMP]},
    "set_publication": {"entity_id": LAMP, "enabled": False, "active_count": 1},
    "set_override": {"entity_id": LAMP, "category": "led_strip"},
    "update_gate_options": {"entity_id": LAMP, "invert_contact": True},
    "update_entity_options": {"entity_id": LAMP, "options": {"invert_contact": True}},
    "set_entity_links": {"entity_id": LAMP, "links": {"temperature": LAMP_TEMP}},
    "import": {"config": {"exposed_entities": [PUMP]}},
    "update_redefinitions": {"entity_id": LAMP, "name": "Кухня"},
    "send_raw_config": {"payload": "{}"},
    "send_raw_state": {"payload": "{}"},
    "inject_sber_message": {"topic": "commands", "payload": _command_payload()},
    "replay_message": {"topic": "commands", "payload": _command_payload()},
    "update_settings": {"settings": {"debounce_delay": 0.9}},
    "trace": {"trace_id": "nope"},
    "diagnose_entity": {"entity_id": LAMP},
    "command_schema": {"entity_id": LAMP},
}
"""Schema-valid extra fields per command (commands not listed take none).

Deliberately *effective* payloads: the non-admin sweep must prove the
guard fires before a request that would otherwise mutate state."""


async def test_capabilities_follow_entry_availability_even_offline(hass, admin, entry):
    """Metadata depends on HA setup, independently of the broker connection."""
    assert await ok(admin, "capabilities") == {"version": 1, "ready": True, "features": ["bridge", "diagnostics"]}
    assert await hass.config_entries.async_unload(entry.entry_id)
    assert await ok(admin, "capabilities") == {"version": 1, "ready": False, "features": []}


async def test_non_admin_is_rejected_for_every_registered_command(
    hass: HomeAssistant,
    guest: Any,
    snapshot: Callable[[], SideEffects],
) -> None:
    """A read-only user cannot reach a single command of this integration.

    The sweep enumerates the *registered* table rather than a hand-kept
    list, so a command added without going through the ``require_admin``
    choke point fails here.  Payloads are schema-valid and mutating on
    purpose: the snapshot comparison proves the guard runs *before* the
    handler, not after it.
    """
    commands = registered_commands(hass)
    assert len(commands) >= 40, "WS command table looks empty — fixture wiring broken"

    before = snapshot()
    unprotected: list[str] = []

    for command in commands:
        short = command.removeprefix(SBER_PREFIX)
        response = await call(guest, short, **VALID_PAYLOADS.get(short, {}))
        if response["success"] or response["error"]["code"] != "unauthorized":
            unprotected.append(f"{short} -> {response.get('error', response)}")

    await hass.async_block_till_done()
    assert not unprotected, f"commands reachable by a non-admin user: {unprotected}"
    snapshot().assert_same_as(before, "non-admin sweep")


async def test_admin_reaches_the_same_commands(hass: HomeAssistant, admin: Any) -> None:
    """Counter-test: the guard must not reject *everyone*.

    Without this, a mutation that raises ``Unauthorized`` unconditionally
    would keep the sweep above green.
    """
    responses = {
        command.removeprefix(SBER_PREFIX): await call(
            admin,
            command.removeprefix(SBER_PREFIX),
            **VALID_PAYLOADS.get(command.removeprefix(SBER_PREFIX), {}),
        )
        for command in registered_commands(hass)
    }
    await hass.async_block_till_done()

    denied = [
        name
        for name, response in responses.items()
        if not response["success"] and response["error"]["code"] == "unauthorized"
    ]
    assert not denied, f"admin was denied: {denied}"


# ---------------------------------------------------------------------------
# Anti-regress: every registered command is schema-guarded and admin-only
# ---------------------------------------------------------------------------


class TestCommandTableInvariants:
    """Structural + behavioural invariants of the registered table."""

    def test_registration_covers_exactly_the_commands_tuple(self, hass: HomeAssistant, entry: Any) -> None:
        """Nothing is registered outside :data:`ws_pkg._COMMANDS`."""
        assert set(registered_commands(hass)) == {command._ws_command for command in ws_pkg._COMMANDS}

    def test_every_command_declares_a_type_bearing_schema(self, hass: HomeAssistant, entry: Any) -> None:
        """Each handler carries a ``type``-anchored voluptuous schema.

        HA stores ``False`` for the degenerate "only ``type``" schema and
        then enforces "no extra keys" itself, so both shapes are legal —
        but a handler registered without going through
        ``@websocket_api.websocket_command`` (no ``_ws_schema`` at all)
        would accept arbitrary payloads and is rejected here.
        """
        offenders: list[str] = []
        for command, (handler, schema) in registered_commands(hass).items():
            if not hasattr(handler, "_ws_schema"):
                offenders.append(f"{command}: no _ws_schema (missing @websocket_command)")
                continue
            if getattr(handler, "_ws_command", None) != command:
                offenders.append(f"{command}: _ws_command mismatch ({handler._ws_command!r})")
            if schema is False:
                continue
            required = {str(key) for key in schema.schema if key.schema == "type"}
            if not required:
                offenders.append(f"{command}: schema has no 'type' key")
            elif schema.schema.get("type") != command:
                offenders.append(f"{command}: schema type pins {schema.schema.get('type')!r}")
        assert not offenders, offenders

    async def test_every_command_rejects_an_unexpected_key(
        self,
        hass: HomeAssistant,
        admin: Any,
        snapshot: Callable[[], SideEffects],
    ) -> None:
        """Behavioural proof that the schema is applied, command by command.

        A command whose schema is missing, or relaxed to
        ``extra=vol.ALLOW_EXTRA``, would silently accept the junk key and
        execute — caught both by the error-code assertion and by the
        side-effect snapshot.
        """
        before = snapshot()
        leaky: list[str] = []

        for command in registered_commands(hass):
            short = command.removeprefix(SBER_PREFIX)
            payload = {**VALID_PAYLOADS.get(short, {}), "__unexpected__": "x"}
            response = await call(admin, short, **payload)
            if response["success"] or response["error"]["code"] != "invalid_format":
                leaky.append(f"{short} -> {response.get('error', response)}")

        await hass.async_block_till_done()
        assert not leaky, f"commands accepting undeclared keys: {leaky}"
        snapshot().assert_same_as(before, "unexpected-key sweep")


class TestConfigPublishRecordsTheDevices:
    """Публикация — момент, когда мост узнаёт, что держит облако.

    :class:`~cloud_device_registry.CloudDeviceRegistry` — то, что делает
    столбец «Известно Сберу» переживающим перезапуск (issue #57). Само
    ЗАПОЛНЕНИЕ реестра не покрывал никто: тесты перезапуска подменяют
    его заглушкой, поэтому мост, ни разу не вызвавший ``note_published``,
    прошёл бы их все — а на живой системе столбец стоял бы в нуле.
    """

    async def test_publish_fills_both_the_view_and_the_storage(
        self, hass: Any, entry: MockConfigEntry, transport: Any
    ) -> None:
        """Публикация конфигурации обязана попасть в реестр и в опции.

        Панель показывает «Известно Сберу» из этого реестра, а следующий
        запуск читает его из опций записи. Если тест упадёт, столбец
        останется нулевым при исправно работающем мосте — устройства
        будут выглядеть неизвестными облаку, хотя они опубликованы.
        """
        bridge = entry.runtime_data.bridge
        expected = list(bridge.enabled_entity_ids)
        assert expected, "фикстура обязана выставить хотя бы одну сущность"
        assert bridge.cloud_known_entities == [], "до публикации реестр пуст"

        await bridge._publisher.publish_config(force=True)
        await hass.async_block_till_done()

        assert bridge.cloud_known_entities == expected, "реестр не увидел опубликованные устройства"
        assert entry.options.get(OPTIONS_KEY) == sorted(expected), (
            "реестр не сохранён в опциях — после перезапуска он снова окажется пустым"
        )

    async def test_nothing_is_never_confirmed_after_a_publish(
        self, hass: Any, entry: MockConfigEntry, transport: Any
    ) -> None:
        """Опубликованное устройство не может считаться неподтверждённым.

        «Ни разу не подтверждено» — единственный счётчик, по которому
        мост поднимает тревогу. Устройство, только что ушедшее в облако,
        в него попадать не должно, иначе предупреждение снова станет
        ложным, как было до issue #57.
        """
        bridge = entry.runtime_data.bridge

        await bridge._publisher.publish_config(force=True)
        await hass.async_block_till_done()

        assert bridge.never_confirmed_entities == []

    async def test_a_skipped_publish_does_not_wipe_the_registry(
        self, hass: Any, entry: MockConfigEntry, transport: Any
    ) -> None:
        """Пропущенная из-за дедупликации публикация не должна стирать память.

        Мост не отправляет конфигурацию, совпадающую с предыдущей
        побайтово. Если бы он при этом всё равно перезаписывал реестр
        пустым списком, «Известно Сберу» обнулялось бы на ровном месте.
        """
        bridge = entry.runtime_data.bridge
        await bridge._publisher.publish_config(force=True)
        await hass.async_block_till_done()
        filled = bridge.cloud_known_entities
        assert filled

        # Второй вызов без force — payload тот же, публикация пропускается.
        await bridge._publisher.publish_config()
        await hass.async_block_till_done()

        assert bridge.cloud_known_entities == filled


class TestBareStatusRequestUpdatesThePanel:
    """«Состояние всех устройств» обязано поднять счётчик в самой панели.

    Затравку реестра из безымянного ``status_request`` (issue #57)
    проверяют юнит-тесты ``test_cloud_known_paths.py``, но только до
    внутреннего множества и опций. Панель читает другое — результат
    WS-команды ``devices`` — и до сих пор ни один тест не связывал эти
    два конца: мост, у которого затравка работает, но счётчик собирается
    из чего-то ещё, прошёл бы всю проверку, а пользователь по-прежнему
    видел бы «Известно Сберу: 0».

    Здесь стенд полный: настоящий HA, настоящий сокет, настоящий мост.
    Запрос приходит через штатный входящий конвейер, а ответ читается
    ровно той командой, которую шлёт панель.
    """

    async def test_bare_status_request_raises_the_known_count(
        self,
        hass: HomeAssistant,
        entry: MockConfigEntry,
        transport: RecordingTransport,
        admin: Any,
    ) -> None:
        """Счётчик панели и опции записи обязаны согласованно вырасти.

        Именно эту картину описал пользователь: облако опрашивает хаб,
        устройства работают, а столбец «Известно Сберу» стоит в нуле.
        Проверяется весь путь — от ``down/status_request`` без списка до
        числа в ответе WS — и то, что в опциях оказались ТЕ ЖЕ
        идентификаторы, иначе следующий запуск снова покажет ноль.
        """
        bridge = entry.runtime_data.bridge
        exposed = list(bridge.enabled_entity_ids)
        assert exposed, "фикстура обязана выставить хотя бы одну сущность"

        before = await ok(admin, "devices")
        assert before["cloud_known_count"] == 0, "до запроса облако ничего не подтверждало"
        assert all(not device["cloud_known"] for device in before["devices"])

        result = await bridge.async_inject_sber_message("status_request", json.dumps({"devices": []}))
        assert result["handled"] is True, "мост не разобрал status_request"
        await hass.async_block_till_done()

        after = await ok(admin, "devices")
        assert after["cloud_known_count"] == len(exposed), (
            "панель по-прежнему показывает «Известно Сберу: 0» после опроса от Сбера"
        )
        assert [device["entity_id"] for device in after["devices"] if device["cloud_known"]] == exposed
        assert entry.options.get(OPTIONS_KEY) == sorted(exposed), (
            "счётчик поднялся только в памяти — после перезапуска он снова обнулится"
        )

        status = await ok(admin, "status")
        assert status["cloud_known"] == exposed


class TestSystemHealth:
    """System information page summary (``system_health.py``)."""

    async def test_bridge_reports_itself_without_secrets(self, hass: HomeAssistant, entry: MockConfigEntry) -> None:
        from homeassistant.components.system_health import get_info

        assert await async_setup_component(hass, "system_health", {})
        await hass.async_block_till_done()

        info = (await get_info(hass))[DOMAIN]

        assert info["exposed_entities"] >= 1
        assert info["connection"] in {"starting", "connecting", "awaiting_ack", "ready", "auth_failed", "disconnected"}
        assert info["other_sber_bridges"] == 0
        assert "test" not in {str(v) for v in info.values()}, "the login must not appear"

    async def test_translations_cover_every_info_key(self, hass: HomeAssistant, entry: MockConfigEntry) -> None:
        import json
        from pathlib import Path

        from custom_components.sber_mqtt_bridge.system_health import system_health_info

        keys = set(await system_health_info(hass))
        base = Path(__file__).parents[2] / "custom_components" / "sber_mqtt_bridge"
        for name in ("strings.json", "translations/en.json", "translations/ru.json"):
            labels = json.loads((base / name).read_text(encoding="utf-8"))["system_health"]["info"]
            assert keys == set(labels), name


class TestDiagnosticEntities:
    """The bridge's own connection / error entities (binary_sensor.py, sensor.py)."""

    @staticmethod
    def _own_entity_ids(hass: HomeAssistant, entry: MockConfigEntry) -> dict[str, str]:
        registry = er.async_get(hass)
        return {e.translation_key: e.entity_id for e in er.async_entries_for_config_entry(registry, entry.entry_id)}

    async def test_entities_are_created_on_a_service_device(self, hass: HomeAssistant, entry: MockConfigEntry) -> None:
        ids = self._own_entity_ids(hass, entry)
        assert set(ids) == {"connected", "phase", "known_to_sber", "never_confirmed", "sber_errors", "last_sber_error"}
        registry = er.async_get(hass)
        device = dr.async_get(hass).async_get(registry.async_get(ids["connected"]).device_id)
        assert device.entry_type is dr.DeviceEntryType.SERVICE
        assert all(registry.async_get(eid).entity_category == EntityCategory.DIAGNOSTIC for eid in ids.values())

    async def test_connection_change_is_pushed_at_once(self, hass: HomeAssistant, entry: MockConfigEntry) -> None:
        connected = self._own_entity_ids(hass, entry)["connected"]
        bridge = entry.runtime_data.bridge
        assert hass.states.get(connected).state == "off"

        bridge._mqtt_service._client = RecordingTransport()
        bridge._mark_connected()
        await hass.async_block_till_done()
        assert hass.states.get(connected).state == "on"

        await bridge._handle_disconnect(RuntimeError("link lost"))
        await hass.async_block_till_done()
        assert hass.states.get(connected).state == "off"

    @staticmethod
    def _record_writes(hass: HomeAssistant, entity_ids: set[str]) -> list[tuple[str, str]]:
        writes: list[tuple[str, str]] = []

        # @callback: runs in the event loop at the write, in order — a plain
        # function listener would run later in the executor.
        @callback
        def _on_state_changed(event: Any) -> None:
            if event.data["entity_id"] in entity_ids:
                writes.append((event.data["entity_id"], event.data["new_state"].state))

        hass.bus.async_listen("state_changed", _on_state_changed)
        return writes

    async def test_platforms_are_push_based_with_unlimited_parallel_updates(
        self, hass: HomeAssistant, entry: MockConfigEntry
    ) -> None:
        from homeassistant.helpers import entity_platform

        from custom_components.sber_mqtt_bridge import binary_sensor, sensor

        assert sensor.PARALLEL_UPDATES == 0
        assert binary_sensor.PARALLEL_UPDATES == 0
        entities = [
            entity
            for platform in entity_platform.async_get_platforms(hass, DOMAIN)
            for entity in platform.entities.values()
        ]
        assert len(entities) == 6
        assert all(entity.should_poll is False for entity in entities)

        # Nothing re-reads the bridge on a timer: a value changed behind the
        # bridge's back (no notification) stays as it was, however long we wait.
        errors = self._own_entity_ids(hass, entry)["sber_errors"]
        entry.runtime_data.bridge._stats.errors_from_sber = 7
        async_fire_time_changed(hass, dt_util.utcnow() + timedelta(minutes=5))
        await hass.async_block_till_done()
        assert hass.states.get(errors).state == "0"

    async def test_sber_error_is_pushed_without_polling(self, hass: HomeAssistant, entry: MockConfigEntry) -> None:
        ids = self._own_entity_ids(hass, entry)
        bridge = entry.runtime_data.bridge
        assert hass.states.get(ids["sber_errors"]).state == "0"

        await bridge._handle_mqtt_message(ERRORS_TOPIC, b'{"code": 42, "message": "bad device"}')
        await hass.async_block_till_done()

        assert hass.states.get(ids["sber_errors"]).state == "1"
        assert hass.states.get(ids["last_sber_error"]).state == "42"

    async def test_message_burst_is_throttled_and_its_last_value_kept(
        self, hass: HomeAssistant, entry: MockConfigEntry
    ) -> None:
        from custom_components.sber_mqtt_bridge.status_notifier import STATUS_UPDATE_COOLDOWN

        errors = self._own_entity_ids(hass, entry)["sber_errors"]
        bridge = entry.runtime_data.bridge
        writes = self._record_writes(hass, {errors})

        for _ in range(20):
            await bridge._handle_mqtt_message(ERRORS_TOPIC, b"{}")
        await hass.async_block_till_done()
        assert writes == [(errors, "1")], "the first error is shown at once, the rest of the burst waits"

        async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=STATUS_UPDATE_COOLDOWN + 1))
        await hass.async_block_till_done()
        assert writes == [(errors, "1"), (errors, "20")]

        async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=3 * STATUS_UPDATE_COOLDOWN))
        await hass.async_block_till_done()
        assert len(writes) == 2, "a quiet bridge writes nothing more"

    async def test_notification_that_changes_nothing_writes_nothing(
        self, hass: HomeAssistant, entry: MockConfigEntry
    ) -> None:
        own = set(self._own_entity_ids(hass, entry).values())
        writes = self._record_writes(hass, own)

        # Counted (messages_received) but shown by no entity.
        await entry.runtime_data.bridge._handle_mqtt_message(f"{SBER_TOPIC_PREFIX}/test/down/unknown", b"{}")
        await hass.async_block_till_done()

        assert writes == []

    async def test_link_change_is_not_held_by_the_throttle(self, hass: HomeAssistant, entry: MockConfigEntry) -> None:
        ids = self._own_entity_ids(hass, entry)
        bridge = entry.runtime_data.bridge
        await bridge._handle_mqtt_message(ERRORS_TOPIC, b"{}")  # opens a cooldown window
        await hass.async_block_till_done()

        bridge._mqtt_service._client = RecordingTransport()
        bridge._mark_connected()
        await hass.async_block_till_done()

        assert hass.states.get(ids["connected"]).state == "on"

    @staticmethod
    def _connect_client(bridge: SberBridge) -> RecordingTransport:
        """Give the bridge a live fake session, as MqttClientService does before its connect hook."""

        class _Client(RecordingTransport):
            messages: tuple[()] = ()

            async def subscribe(self, topic: str) -> None:
                return

        client = _Client()
        bridge._mqtt_service._client = client  # type: ignore[assignment]
        bridge._mqtt_service._connected = True
        return client

    async def test_phase_follows_the_handshake_and_the_guard_timeout(
        self, hass: HomeAssistant, entry: MockConfigEntry
    ) -> None:
        from custom_components.sber_mqtt_bridge.sber_bridge import RECONNECT_GRACE_TIMEOUT

        phase = self._own_entity_ids(hass, entry)["phase"]
        bridge = entry.runtime_data.bridge
        assert hass.states.get(phase).state == "connecting"

        client = self._connect_client(bridge)
        await bridge._handle_mqtt_connected(client)  # type: ignore[arg-type]
        await hass.async_block_till_done()
        assert hass.states.get(phase).state == "awaiting_ack"

        # Sber never answers: the guard's fallback timer clears it, with no
        # MQTT message to carry the change.
        async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=RECONNECT_GRACE_TIMEOUT + 1))
        await hass.async_block_till_done()
        assert hass.states.get(phase).state == "ready"

    async def test_phase_is_never_ready_before_sber_acknowledges_the_session(
        self, hass: HomeAssistant, entry: MockConfigEntry
    ) -> None:
        phase = self._own_entity_ids(hass, entry)["phase"]
        bridge = entry.runtime_data.bridge
        writes = self._record_writes(hass, {phase})

        client = self._connect_client(bridge)
        await bridge._handle_mqtt_connected(client)  # type: ignore[arg-type]
        await hass.async_block_till_done()
        await bridge._handle_mqtt_message(f"{SBER_TOPIC_PREFIX}/test/down/status_request", b'{"devices": []}')
        await hass.async_block_till_done()

        assert [state for _, state in writes] == ["awaiting_ack", "ready"], (
            "an automation on phase=ready fired before Sber had the device list"
        )

    async def test_phase_is_never_ready_when_ha_finishes_starting_mid_handshake(
        self, hass: HomeAssistant, entry: MockConfigEntry
    ) -> None:
        phase = self._own_entity_ids(hass, entry)["phase"]
        bridge = entry.runtime_data.bridge
        bridge._ha_ready.clear()  # as after a cold HA start: connected before HA is up
        writes = self._record_writes(hass, {phase})

        client = self._connect_client(bridge)
        handshake = asyncio.ensure_future(bridge._handle_mqtt_connected(client))  # type: ignore[arg-type]
        async with asyncio.timeout(2):
            while not writes:  # noqa: ASYNC110 — the handshake has no completion hook to await
                await asyncio.sleep(0)
        assert [state for _, state in writes] == ["starting"]
        assert not handshake.done(), "the handshake must wait for HA before publishing"

        bridge._on_homeassistant_started(None)  # type: ignore[arg-type]
        await handshake
        await hass.async_block_till_done()
        await bridge.async_inject_sber_message("status_request", b'{"devices": []}')
        await hass.async_block_till_done()

        assert [state for _, state in writes] == ["starting", "awaiting_ack", "ready"]

    async def test_injected_sber_messages_are_pushed_without_polling(
        self, hass: HomeAssistant, entry: MockConfigEntry
    ) -> None:
        """DevTools Inject / Replay bypass the MQTT handler but change the same values."""
        ids = self._own_entity_ids(hass, entry)
        bridge = entry.runtime_data.bridge

        await bridge.async_inject_sber_message("errors", b'{"code": 42}')
        await hass.async_block_till_done()
        assert hass.states.get(ids["sber_errors"]).state == "1"
        assert hass.states.get(ids["last_sber_error"]).state == "42"

        client = self._connect_client(bridge)
        await bridge._handle_mqtt_connected(client)  # type: ignore[arg-type]
        await hass.async_block_till_done()
        assert hass.states.get(ids["phase"]).state == "awaiting_ack"
        assert hass.states.get(ids["never_confirmed"]).state != "0"

        await bridge.async_inject_sber_message("status_request", b'{"devices": []}')
        await hass.async_block_till_done()
        assert hass.states.get(ids["phase"]).state == "ready"
        assert hass.states.get(ids["never_confirmed"]).state == "0"

    async def test_entities_are_unavailable_once_the_bridge_stops(
        self, hass: HomeAssistant, entry: MockConfigEntry
    ) -> None:
        ids = self._own_entity_ids(hass, entry)
        assert all(hass.states.get(eid).state != "unavailable" for eid in ids.values())

        await entry.runtime_data.bridge.async_stop()
        await hass.async_block_till_done()

        assert {key: hass.states.get(eid).state for key, eid in ids.items()} == dict.fromkeys(ids, "unavailable")

    async def test_own_entities_are_never_offered_for_export(
        self, hass: HomeAssistant, entry: MockConfigEntry, admin: Any
    ) -> None:
        from custom_components.sber_mqtt_bridge.entity_selection import SelectionCatalog

        own = set(self._own_entity_ids(hass, entry).values())
        assert not own & set(SelectionCatalog(hass, set()).bulk(["binary_sensor", "sensor"]).additions)
        for category in ("sensor_temp", "relay"):
            result = await ok(admin, "list_devices_for_category", category=category)
            offered = {d["primary"]["entity_id"] for d in result["devices"]}
            assert not own & offered, category


class TestAuthFailureIsVisible:
    """A refused MQTT password is reported as such everywhere, not as "disconnected".

    The bridge stops reconnecting once the broker refuses the credentials,
    so a user who missed Home Assistant's re-authentication prompt only saw
    "disconnected" — indistinguishable from a network outage that heals by
    itself.  Every surface must name the real cause, and a successful
    reauth (which reloads the entry) must clear it.
    """

    @staticmethod
    async def _surfaces(hass: HomeAssistant, entry: MockConfigEntry, client: Any) -> dict[str, Any]:
        from custom_components.sber_mqtt_bridge.diagnostics import async_get_config_entry_diagnostics
        from custom_components.sber_mqtt_bridge.system_health import system_health_info

        await hass.async_block_till_done()
        ids = TestDiagnosticEntities._own_entity_ids(hass, entry)
        diagnostics = await async_get_config_entry_diagnostics(hass, entry)
        return {
            "status": await ok(client, "status"),
            "phase_sensor": hass.states.get(ids["phase"]).state,
            "connected_sensor": hass.states.get(ids["connected"]).state,
            "diagnostics": diagnostics["bridge"],
            "system_health": (await system_health_info(hass))["connection"],
        }

    async def test_refused_password_is_shown_and_cleared_by_reauth(
        self, hass: HomeAssistant, entry: MockConfigEntry, admin: Any
    ) -> None:
        from aiomqtt.exceptions import MqttConnectError
        from homeassistant.config_entries import SOURCE_REAUTH
        from paho.mqtt.client import convert_connack_rc_to_reason_code

        bridge = entry.runtime_data.bridge
        # Negative CONNACK exactly as aiomqtt raises it for a wrong password.
        keep_retrying = await bridge._handle_disconnect(MqttConnectError(convert_connack_rc_to_reason_code(4)))
        assert keep_retrying is False

        failed = await self._surfaces(hass, entry, admin)
        status = failed["status"]
        assert status["phase"] == "auth_failed"
        assert status["auth_failed"] is True
        assert status["health"]["score"] == "unhealthy"
        assert "MQTT login or password rejected by Sber" in status["health"]["issues"]
        assert "disconnected" not in status["health"]["issues"]
        assert failed["phase_sensor"] == "auth_failed"
        assert failed["connected_sensor"] == "off"
        assert failed["diagnostics"]["phase"] == "auth_failed"
        assert failed["diagnostics"]["auth_failed"] is True
        assert failed["system_health"] == "auth_failed"

        # The user enters the new password in the reauth flow the bridge opened.
        flows = [f for f in hass.config_entries.flow.async_progress() if f["context"]["source"] == SOURCE_REAUTH]
        assert len(flows) == 1
        with patch.object(cf, "_validate_sber_connection", return_value=None):
            result = await hass.config_entries.flow.async_configure(
                flows[0]["flow_id"], {CONF_SBER_PASSWORD: "new_pass"}
            )
            await hass.async_block_till_done()
        assert result["reason"] == "reauth_successful"
        assert entry.state is ConfigEntryState.LOADED
        assert entry.runtime_data.bridge is not bridge, "reauth must restart the bridge with the new password"

        recovered = await self._surfaces(hass, entry, admin)
        assert recovered["status"]["auth_failed"] is False
        assert recovered["status"]["phase"] != "auth_failed"
        assert "MQTT login or password rejected by Sber" not in recovered["status"]["health"]["issues"]
        assert recovered["phase_sensor"] != "auth_failed"
        assert recovered["diagnostics"]["auth_failed"] is False
        assert recovered["system_health"] != "auth_failed"


# ---------------------------------------------------------------------------
# Panel changes are hot-applied: the MQTT session survives them
# ---------------------------------------------------------------------------


CONFIG_TOPIC = f"{SBER_TOPIC_PREFIX}/test/up/config"
"""``up/config`` topic of the bridge configured by the ``entry`` fixture."""

STATUS_TOPIC = f"{SBER_TOPIC_PREFIX}/test/up/status"
"""``up/status`` topic of the bridge configured by the ``entry`` fixture."""


def _fire_entity_changes_publish(hass: HomeAssistant) -> None:
    """Move time past the hot-apply debounce window."""
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=ENTITY_CHANGES_PUBLISH_DELAY + 1))


@pytest.fixture
def session_spy(monkeypatch: pytest.MonkeyPatch, hass: HomeAssistant) -> dict[str, int]:
    """Count entry reloads and MQTT service stops (i.e. dropped sessions)."""
    counts = {"reload": 0, "schedule_reload": 0, "mqtt_stop": 0}
    real_reload = hass.config_entries.async_reload
    real_schedule = hass.config_entries.async_schedule_reload
    real_stop = MqttClientService.stop

    async def _reload(entry_id: str) -> bool:
        counts["reload"] += 1
        return await real_reload(entry_id)

    def _schedule(entry_id: str) -> None:
        counts["schedule_reload"] += 1
        real_schedule(entry_id)

    async def _stop(self: MqttClientService) -> None:
        counts["mqtt_stop"] += 1
        await real_stop(self)

    monkeypatch.setattr(hass.config_entries, "async_reload", _reload)
    monkeypatch.setattr(hass.config_entries, "async_schedule_reload", _schedule)
    monkeypatch.setattr(MqttClientService, "stop", _stop)
    return counts


class TestPanelChangesKeepTheMqttSession:
    """Every panel click used to reload the entry: MQTT dropped, full list re-sent.

    Sber reads each ``up/config`` as the complete device list, so the
    reconnect + republish made devices blink out in the Sber app on every
    change.  The change must now be applied to the *same* bridge, and its
    config must reach Sber once, through the config gate.
    """

    @pytest.mark.parametrize(
        ("command", "payload"),
        [
            ("add_entities", {"entity_ids": [PUMP]}),
            ("remove_entities", {"entity_ids": [LAMP]}),
            ("set_override", {"entity_id": LAMP, "category": "led_strip"}),
            ("clear_all", {}),
            ("set_entity_links", {"entity_id": LAMP, "links": {"temperature": LAMP_TEMP}}),
            ("import", {"config": {"exposed_entities": [LAMP, PUMP]}}),
        ],
    )
    async def test_change_does_not_reload_or_disconnect(
        self,
        hass: HomeAssistant,
        admin: Any,
        entry: MockConfigEntry,
        transport: RecordingTransport,
        session_spy: dict[str, int],
        command: str,
        payload: dict[str, Any],
    ) -> None:
        bridge_before = entry.runtime_data.bridge

        await ok(admin, command, **payload)
        await hass.async_block_till_done()
        _fire_entity_changes_publish(hass)
        await hass.async_block_till_done()

        assert session_spy == {"reload": 0, "schedule_reload": 0, "mqtt_stop": 0}, (
            f"{command} tore the MQTT session down"
        )
        assert entry.state is ConfigEntryState.LOADED
        assert entry.runtime_data.bridge is bridge_before
        assert bridge_before.is_connected

    async def test_burst_of_changes_is_published_once_through_the_gate(
        self,
        hass: HomeAssistant,
        admin: Any,
        entry: MockConfigEntry,
        transport: RecordingTransport,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Three quick edits → the running bridge follows each, Sber gets one config with the final list."""
        bridge = entry.runtime_data.bridge
        gate = bridge._config_gate
        gate_calls: list[bool] = []
        real_publish_when_ready = gate.publish_when_ready

        async def _spy() -> bool:
            result = await real_publish_when_ready()
            gate_calls.append(result)
            return result

        monkeypatch.setattr(gate, "publish_when_ready", _spy)

        await ok(admin, "add_entities", entity_ids=[PUMP])
        assert bridge.enabled_entity_ids == [LAMP, PUMP], "the change must be visible to the panel at once"
        await ok(admin, "set_override", entity_id=PUMP, category="relay")
        await ok(admin, "set_entity_links", entity_id=LAMP, links={"temperature": LAMP_TEMP})
        await hass.async_block_till_done()
        assert [t for t, _ in transport.published if t == CONFIG_TOPIC] == [], (
            "the publish must wait for the burst to go quiet"
        )

        _fire_entity_changes_publish(hass)
        await hass.async_block_till_done()

        configs = [json.loads(body) for topic, body in transport.published if topic == CONFIG_TOPIC]
        assert len(configs) == 1, f"expected one config publish, got {len(configs)}"
        assert gate_calls == [True], "the config must go out through ConfigPublishGate"
        devices = {device["id"]: device for device in configs[0]["devices"]}
        assert {LAMP, PUMP} <= set(devices)
        assert devices[PUMP]["model"]["category"] == "relay"
        topics = [topic for topic, _ in transport.published]
        assert STATUS_TOPIC in topics, "current states must follow the config"
        assert topics.index(STATUS_TOPIC) > topics.index(CONFIG_TOPIC)

    async def test_change_during_a_publish_gets_one_more_round_not_a_parallel_one(
        self,
        hass: HomeAssistant,
        admin: Any,
        entry: MockConfigEntry,
        transport: RecordingTransport,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Publishes are serialised: the later change is published after the running one, never lost."""
        bridge = entry.runtime_data.bridge
        gate = bridge._config_gate
        real_publish_when_ready = gate.publish_when_ready
        release = asyncio.Event()
        in_flight = 0
        max_in_flight = 0
        rounds: list[list[str]] = []

        async def _serialised() -> bool:
            nonlocal in_flight, max_in_flight
            in_flight += 1
            max_in_flight = max(max_in_flight, in_flight)
            try:
                rounds.append(list(bridge.enabled_entity_ids))
                if len(rounds) == 1:
                    async with asyncio.timeout(5):
                        await release.wait()
                return await real_publish_when_ready()
            finally:
                in_flight -= 1

        monkeypatch.setattr(gate, "publish_when_ready", _serialised)

        await ok(admin, "add_entities", entity_ids=[PUMP])
        _fire_entity_changes_publish(hass)
        await asyncio.sleep(0)
        assert rounds == [[LAMP, PUMP]], "fixture: the first publish is in flight"

        await ok(admin, "remove_entities", entity_ids=[LAMP])
        _fire_entity_changes_publish(hass)
        await asyncio.sleep(0)
        assert len(rounds) == 1, "a second publish must not start while one is running"

        release.set()
        await hass.async_block_till_done()

        assert rounds == [[LAMP, PUMP], [PUMP]]
        assert max_in_flight == 1
        configs = [json.loads(body) for topic, body in transport.published if topic == CONFIG_TOPIC]
        assert [device["id"] for device in configs[-1]["devices"] if device["id"] != "root"] == [PUMP]

    async def test_stopped_bridge_ignores_entity_changes(
        self, hass: HomeAssistant, entry: MockConfigEntry, transport: RecordingTransport
    ) -> None:
        """A late caller holding a stopped bridge must not rebuild it or arm a publish."""
        bridge = entry.runtime_data.bridge
        await bridge.async_stop()
        hass.config_entries.async_update_entry(entry, options={**entry.options, CONF_EXPOSED_ENTITIES: [LAMP, PUMP]})

        bridge.async_apply_entity_changes("late panel call")
        _fire_entity_changes_publish(hass)
        await hass.async_block_till_done()

        assert bridge.enabled_entity_ids == [LAMP]
        assert transport.published == []

    async def test_nothing_is_published_after_unload(
        self,
        hass: HomeAssistant,
        admin: Any,
        entry: MockConfigEntry,
        transport: RecordingTransport,
    ) -> None:
        """A change still waiting for its publish must die with the entry."""
        await ok(admin, "add_entities", entity_ids=[PUMP])
        await hass.async_block_till_done()
        bridge = entry.runtime_data.bridge

        assert await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()
        # The recorder outlives the stopped service: re-attach it so a stray
        # publish would still be seen instead of failing on "not connected".
        bridge._mqtt_service._client = transport
        bridge._mqtt_service._connected = True
        transport.published.clear()

        _fire_entity_changes_publish(hass)
        await hass.async_block_till_done()

        assert transport.published == []

    async def test_unload_cancels_a_publish_in_flight(
        self,
        hass: HomeAssistant,
        admin: Any,
        entry: MockConfigEntry,
        transport: RecordingTransport,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """The publish task is owned by the bridge: stopping it cancels the task, states never go out."""
        bridge = entry.runtime_data.bridge
        release = asyncio.Event()
        started = asyncio.Event()
        cancelled: list[bool] = []

        async def _blocked() -> bool:
            started.set()
            try:
                await release.wait()
            except asyncio.CancelledError:
                cancelled.append(True)
                raise
            return True

        monkeypatch.setattr(bridge._config_gate, "publish_when_ready", _blocked)

        await ok(admin, "add_entities", entity_ids=[PUMP])
        _fire_entity_changes_publish(hass)
        async with asyncio.timeout(5):
            await started.wait()
        transport.published.clear()

        try:
            await bridge.async_stop()
            assert cancelled == [True], "async_stop left the publish task running"
        finally:
            release.set()
        await hass.async_block_till_done()
        assert transport.published == []

    async def test_import_replaces_an_unsaved_redefinition(
        self,
        hass: HomeAssistant,
        admin: Any,
        entry: MockConfigEntry,
    ) -> None:
        """An import replaces the redefinitions, including a rename not persisted yet.

        With the reload, stopping the old bridge flushed its pending
        redefinition snapshot over the options the import had just written;
        a hot apply that merged the in-memory map in would keep it too.
        """
        await ok(admin, "update_redefinitions", entity_id=LAMP, name="Старое имя")

        await ok(
            admin,
            "import",
            config={"exposed_entities": [LAMP, PUMP], "redefinitions": {PUMP: {"room": "Кухня"}}},
        )
        await hass.async_block_till_done()
        _fire_entity_changes_publish(hass)
        # Past the redefinitions store's own debounce window as well.
        async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=10))
        await hass.async_block_till_done()

        # The imported map is the whole truth: the lamp's unsaved rename is gone.
        assert entry.options["redefinitions"] == {PUMP: {"room": "Кухня"}}
        assert entry.runtime_data.bridge.redefinitions == {PUMP: {"room": "Кухня"}}

    async def test_imported_redefinitions_survive_a_reload(
        self,
        hass: HomeAssistant,
        admin: Any,
        entry: MockConfigEntry,
    ) -> None:
        """Stopping the bridge right after an import must not flush the older rename over it.

        The redefinitions store flushes whatever it still holds on shutdown;
        a rename made just before the import, still inside the debounce,
        would otherwise be written back over the imported map by the reload.
        """
        await ok(admin, "update_redefinitions", entity_id=LAMP, name="Старое имя")
        await ok(admin, "import", config={"redefinitions": {LAMP: {"room": "Кухня"}}})

        assert await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()
        async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=10))
        await hass.async_block_till_done()

        assert entry.options["redefinitions"] == {LAMP: {"room": "Кухня"}}
        assert entry.runtime_data.bridge.redefinitions == {LAMP: {"room": "Кухня"}}

    @staticmethod
    async def _rename_twice(hass: HomeAssistant, admin: Any) -> None:
        """Persist ``A`` for the lamp, then rename it to ``B`` and leave that unsaved."""
        await ok(admin, "update_redefinitions", entity_id=LAMP, name="A")
        async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=10))
        await hass.async_block_till_done()
        await ok(admin, "update_redefinitions", entity_id=LAMP, name="B")

    @staticmethod
    async def _settle(hass: HomeAssistant) -> None:
        """Run past the hot-apply publish and the redefinitions store debounce."""
        await hass.async_block_till_done()
        async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=30))
        await hass.async_block_till_done()

    @pytest.mark.parametrize(
        ("command", "payload"),
        [
            ("add_entities", {"entity_ids": [PUMP]}),
            ("set_override", {"entity_id": LAMP, "category": "led_strip"}),
            ("set_entity_links", {"entity_id": LAMP, "links": {"temperature": LAMP_TEMP}}),
        ],
    )
    async def test_unsaved_rename_survives_a_following_change(
        self,
        hass: HomeAssistant,
        admin: Any,
        entry: MockConfigEntry,
        transport: RecordingTransport,
        command: str,
        payload: dict[str, Any],
    ) -> None:
        """A rename still inside the store's debounce is not reverted by the next panel change.

        The reload used to flush it while stopping the old bridge; the hot
        apply reloads entities with the persisted options winning, which
        put back the previous name and then persisted it.
        """
        bridge = entry.runtime_data.bridge
        await self._rename_twice(hass, admin)

        await ok(admin, command, **payload)
        assert bridge.redefinitions[LAMP] == {"name": "B"}, "the running bridge lost the rename"
        await self._settle(hass)

        assert bridge.redefinitions[LAMP] == {"name": "B"}
        assert entry.options["redefinitions"][LAMP] == {"name": "B"}
        configs = [json.loads(body) for topic, body in transport.published if topic == CONFIG_TOPIC]
        lamp = next(device for device in configs[-1]["devices"] if device["id"] == LAMP)
        assert lamp["name"] == "B", "Sber was sent the old name"

    async def test_unsaved_rename_and_wizard_names_both_survive(
        self, hass: HomeAssistant, admin: Any, entry: MockConfigEntry
    ) -> None:
        """The add-device wizard writes redefinitions itself; neither side may overwrite the other."""
        bridge = entry.runtime_data.bridge
        await self._rename_twice(hass, admin)

        await ok(
            admin,
            "add_ha_device",
            device_id=er.async_get(hass).async_get(PUMP).device_id,
            primary_entity_id=PUMP,
            category="relay",
            name="Насос",
            room="Кухня",
        )
        await self._settle(hass)

        expected = {LAMP: {"name": "B"}, PUMP: {"name": "Насос", "room": "Кухня"}}
        assert bridge.redefinitions == expected
        assert entry.options["redefinitions"] == expected

    async def test_wizard_rename_of_a_renamed_device_wins_per_field(
        self, hass: HomeAssistant, admin: Any, entry: MockConfigEntry
    ) -> None:
        """The wizard's later write wins for the field it set; the unsaved edit keeps the rest."""
        bridge = entry.runtime_data.bridge
        await self._rename_twice(hass, admin)
        await ok(admin, "update_redefinitions", entity_id=LAMP, room="Спальня")

        await ok(
            admin,
            "add_ha_device",
            device_id=er.async_get(hass).async_get(LAMP).device_id,
            primary_entity_id=LAMP,
            category="light",
            name="Мастер",
        )
        await self._settle(hass)

        assert bridge.redefinitions[LAMP] == {"name": "Мастер", "room": "Спальня"}
        assert entry.options["redefinitions"][LAMP] == {"name": "Мастер", "room": "Спальня"}


async def test_input_boolean_category_change_keeps_metadata_and_complete_config(
    hass: HomeAssistant,
    admin: Any,
    entry: MockConfigEntry,
    transport: RecordingTransport,
) -> None:
    """Changing the logical representation preserves the other exported devices."""
    entity_id = "input_boolean.guest_mode"
    er.async_get(hass).async_get_or_create(
        "input_boolean",
        "input_boolean",
        "guest-mode-uid",
        suggested_object_id="guest_mode",
    )
    hass.states.async_set(entity_id, "on", {"friendly_name": "Guest mode"})
    await ok(admin, "add_entities", entity_ids=[entity_id])
    await ok(admin, "update_redefinitions", entity_id=entity_id, name="Гостевой режим", room="Гостиная")
    bridge = entry.runtime_data.bridge
    assert bridge.entities[entity_id].category == "scenario_button"

    await ok(admin, "set_override", entity_id=entity_id, category="relay")
    await hass.async_block_till_done()
    _fire_entity_changes_publish(hass)
    await hass.async_block_till_done()

    assert entry.runtime_data.bridge is bridge
    assert set(bridge.enabled_entity_ids) == {LAMP, entity_id}
    assert bridge.entities[entity_id].category == "relay"
    assert bridge.redefinitions[entity_id] == {"name": "Гостевой режим", "room": "Гостиная"}
    configs = [json.loads(body) for topic, body in transport.published if topic == CONFIG_TOPIC]
    assert configs
    devices = {device["id"]: device for device in configs[-1]["devices"]}
    assert set(devices) == {"root", LAMP, entity_id}
    assert devices[entity_id]["name"] == "Гостевой режим"
    assert devices[entity_id]["room"] == "Гостиная"

    await ok(admin, "set_override", entity_id=entity_id, category="auto")
    assert bridge.entities[entity_id].category == "scenario_button"
    assert bridge.redefinitions[entity_id] == {"name": "Гостевой режим", "room": "Гостиная"}


@pytest.mark.parametrize(("domain", "service"), [("input_button", "press"), ("scene", "turn_on")])
async def test_action_events_from_real_ha_services_reach_sber(
    hass: HomeAssistant,
    admin: Any,
    entry: MockConfigEntry,
    transport: RecordingTransport,
    domain: str,
    service: str,
) -> None:
    """Real action services, orphan wizard selection and transient MQTT events."""
    entity_id = f"{domain}.sber_action_test"
    if domain == "input_button":
        assert await async_setup_component(hass, domain, {domain: {"sber_action_test": {"name": "Sber action test"}}})
    else:
        assert await async_setup_component(
            hass, "input_boolean", {"input_boolean": {"sber_scene_target": {"name": "Sber scene target"}}}
        )
        assert await async_setup_component(
            hass,
            "scene",
            {
                "scene": [
                    {
                        "name": "Sber action test",
                        "id": "sber-action-test",
                        "entities": {"input_boolean.sber_scene_target": "on"},
                    }
                ]
            },
        )
    await hass.async_block_till_done()
    assert hass.states.get(entity_id) is not None
    candidates = await ok(admin, "list_devices_for_category", category="scenario_button")
    candidate = next(device for device in candidates["devices"] if device["primary"]["entity_id"] == entity_id)
    assert candidate["already_exposed"] is False
    assert er.async_get(hass).async_get(entity_id).device_id is None
    await ok(admin, "add_entities", entity_ids=[entity_id])
    bridge = entry.runtime_data.bridge
    assert bridge.entities[entity_id].category == "scenario_button"
    _fire_entity_changes_publish(hass)
    await hass.async_block_till_done()
    configs = [json.loads(body) for topic, body in transport.published if topic == CONFIG_TOPIC]
    device = next(device for device in configs[-1]["devices"] if device["id"] == entity_id)
    model = device["model"]
    assert model["category"] == "scenario_button"
    assert model["allowed_values"]["button_event"]["enum_values"]["values"] == ["click"]

    def events() -> list[str]:
        return [
            state["value"]["enum_value"]
            for topic, body in transport.published
            if topic == STATUS_TOPIC
            for state in json.loads(body)["devices"].get(entity_id, {}).get("states", [])
            if state["key"] == "button_event"
        ]

    transport.published.clear()
    await bridge._publish_states(None, force=True)
    assert events() == []
    for _ in range(2):
        transport.published.clear()
        await hass.services.async_call(domain, service, {"entity_id": entity_id}, blocking=True)
        await hass.async_block_till_done()
        async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=2))
        await hass.async_block_till_done()
        assert events() == ["click"]
        transport.published.clear()
        await bridge._publish_states(None, force=True)
        assert events() == []


@pytest.mark.parametrize("domain", ["input_button", "scene"])
async def test_momentary_relay_command_reaches_real_ha_action(
    hass: HomeAssistant,
    admin: Any,
    entry: MockConfigEntry,
    transport: RecordingTransport,
    domain: str,
) -> None:
    """Sber on/on/off drives real services, reports off, and preserves metadata."""
    entity_id = f"{domain}.sber_action_test"
    if domain == "input_button":
        assert await async_setup_component(hass, domain, {domain: {"sber_action_test": {"name": "Sber action test"}}})
    else:
        assert await async_setup_component(
            hass, "input_boolean", {"input_boolean": {"sber_scene_target": {"name": "Target"}}}
        )
        assert await async_setup_component(
            hass,
            "scene",
            {
                "scene": [
                    {
                        "name": "Sber action test",
                        "id": "momentary-scene",
                        "entities": {"input_boolean.sber_scene_target": "on"},
                    }
                ]
            },
        )
    await hass.async_block_till_done()
    candidates = await ok(admin, "list_devices_for_category", category="relay")
    assert any(device["primary"]["entity_id"] == entity_id for device in candidates["devices"])
    assert er.async_get(hass).async_get(entity_id).device_id is None
    await ok(admin, "add_entities", entity_ids=[entity_id])
    await ok(admin, "update_redefinitions", entity_id=entity_id, name="Кнопа2", room="Коридор")
    await ok(admin, "set_override", entity_id=entity_id, category="relay")
    bridge = entry.runtime_data.bridge
    _fire_entity_changes_publish(hass)
    await hass.async_block_till_done()
    configs = [json.loads(body) for topic, body in transport.published if topic == CONFIG_TOPIC]
    devices = {d["id"]: d for d in configs[-1]["devices"]}
    assert set(devices) == {"root", LAMP, entity_id}
    assert devices[entity_id]["name"] == "Кнопа2"
    assert devices[entity_id]["room"] == "Коридор"
    assert devices[entity_id]["model"]["category"] == "relay"
    assert set(devices[entity_id]["model"]["features"]) == {"online", "on_off"}

    for value in (True, True, False):
        transport.published.clear()
        before = hass.states.get(entity_id).state
        payload = {
            "devices": {entity_id: {"states": [{"key": "on_off", "value": {"type": "BOOL", "bool_value": value}}]}}
        }
        await bridge._handle_sber_command(json.dumps(payload).encode())
        await hass.async_block_till_done()
        async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=2))
        await hass.async_block_till_done()
        after = hass.states.get(entity_id).state
        assert (after != before) is value
        published = [
            json.loads(body)["devices"][entity_id]["states"]
            for topic, body in transport.published
            if topic == STATUS_TOPIC and entity_id in json.loads(body)["devices"]
        ]
        assert published
        for states in published:
            values = {state["key"]: state["value"] for state in states}
            assert values["online"]["bool_value"] is True
            assert values["on_off"]["bool_value"] is False
            assert "button_event" not in values
    assert bridge.command_confirm.snapshot() == []
    if domain == "scene":
        assert hass.states.get("input_boolean.sber_scene_target").state == "on"

    last_state = hass.states.get(entity_id).state
    for state in (None, last_state):
        transport.published.clear()
        if state is None:
            hass.states.async_remove(entity_id)
        else:
            hass.states.async_set(entity_id, state)
        await hass.async_block_till_done()
        async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=2))
        await hass.async_block_till_done()
        assert bridge.entities[entity_id].is_online is (state is not None)
        assert any(
            topic == STATUS_TOPIC and entity_id in json.loads(body)["devices"] for topic, body in transport.published
        )


async def test_input_boolean_relay_publishes_real_ha_service_results(
    hass: HomeAssistant,
    admin: Any,
    entry: MockConfigEntry,
    transport: RecordingTransport,
) -> None:
    """Commands travel through HA services and the real state-change forwarder."""
    entity_id = "input_boolean.guest_mode"
    er.async_get(hass).async_get_or_create(
        "input_boolean",
        "input_boolean",
        "guest-mode-uid",
        suggested_object_id="guest_mode",
    )
    hass.states.async_set(entity_id, "off")
    await ok(admin, "add_entities", entity_ids=[entity_id])
    await ok(admin, "set_override", entity_id=entity_id, category="relay")
    bridge = entry.runtime_data.bridge
    calls = []

    async def change_boolean(call):
        calls.append(call.service)
        hass.states.async_set(entity_id, "on" if call.service == "turn_on" else "off")

    hass.services.async_register("input_boolean", "turn_on", change_boolean)
    hass.services.async_register("input_boolean", "turn_off", change_boolean)

    for value in (True, True, False):
        transport.published.clear()
        payload = {
            "devices": {
                entity_id: {
                    "states": [
                        {"key": "on_off", "value": {"type": "BOOL", "bool_value": value}},
                    ]
                }
            }
        }
        await bridge._handle_sber_command(json.dumps(payload).encode())
        await hass.async_block_till_done()
        async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=2))
        await hass.async_block_till_done()
        states = [
            json.loads(body)["devices"][entity_id]["states"]
            for topic, body in transport.published
            if topic == STATUS_TOPIC and entity_id in json.loads(body)["devices"]
        ]
        assert states
        final = {item["key"]: item["value"] for item in states[-1]}
        assert final["on_off"]["bool_value"] is value
        assert "button_event" not in final

    assert calls == ["turn_on", "turn_on", "turn_off"]


async def test_removed_input_boolean_relay_goes_offline_and_recovers(
    hass: HomeAssistant,
    admin: Any,
    entry: MockConfigEntry,
    transport: RecordingTransport,
) -> None:
    """A removed HA state is an offline helper, not a permanently on relay."""
    entity_id = "input_boolean.guest_mode"
    er.async_get(hass).async_get_or_create(
        "input_boolean",
        "input_boolean",
        "guest-mode-uid",
        suggested_object_id="guest_mode",
    )
    hass.states.async_set(entity_id, "on")
    await ok(admin, "add_entities", entity_ids=[entity_id])
    await ok(admin, "set_override", entity_id=entity_id, category="relay")
    await hass.async_block_till_done()
    bridge = entry.runtime_data.bridge
    assert bridge.entities[entity_id].is_online

    for removed in (True, False):
        transport.published.clear()
        if removed:
            hass.states.async_remove(entity_id)
        else:
            hass.states.async_set(entity_id, "on")
        await hass.async_block_till_done()
        async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=2))
        await hass.async_block_till_done()
        assert bridge.entities[entity_id].is_online is not removed
        payloads = [
            json.loads(body)["devices"][entity_id]["states"]
            for topic, body in transport.published
            if topic == STATUS_TOPIC and entity_id in json.loads(body)["devices"]
        ]
        assert payloads
        values = {item["key"]: item["value"] for item in payloads[-1]}
        assert values["online"]["bool_value"] is not removed
        assert "button_event" not in values
        if not removed:
            assert values["on_off"]["bool_value"] is True


class TestOptionsFlowAppliesLiveChangesWithoutReload:
    """The options flow (``OptionsFlowWithReload``) reloaded on every save."""

    async def _select_entities(self, hass: HomeAssistant, entry: MockConfigEntry, entity_ids: list[str]) -> None:
        result = await hass.config_entries.options.async_init(entry.entry_id)
        result = await hass.config_entries.options.async_configure(result["flow_id"], {"action": "advanced"})
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"next_step_id": "select_entities_menu"}
        )
        result = await hass.config_entries.options.async_configure(result["flow_id"], {"selection_mode": "manual"})
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {CONF_EXPOSED_ENTITIES: entity_ids}
        )
        assert result["type"] == "create_entry", result
        await hass.async_block_till_done()

    async def test_entity_selection_is_applied_live(
        self, hass: HomeAssistant, entry: MockConfigEntry, session_spy: dict[str, int]
    ) -> None:
        bridge_before = entry.runtime_data.bridge

        await self._select_entities(hass, entry, [LAMP, PUMP])

        assert entry.options[CONF_EXPOSED_ENTITIES] == [LAMP, PUMP]
        assert session_spy == {"reload": 0, "schedule_reload": 0, "mqtt_stop": 0}
        assert entry.runtime_data.bridge is bridge_before
        assert bridge_before.enabled_entity_ids == [LAMP, PUMP]

    async def test_unsaved_rename_survives_an_entity_selection(
        self, hass: HomeAssistant, admin: Any, entry: MockConfigEntry
    ) -> None:
        """Saving the options flow right after a rename keeps the rename."""
        bridge = entry.runtime_data.bridge
        await ok(admin, "update_redefinitions", entity_id=LAMP, name="A")
        async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=10))
        await hass.async_block_till_done()
        await ok(admin, "update_redefinitions", entity_id=LAMP, name="B")

        await self._select_entities(hass, entry, [LAMP, PUMP])
        async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=30))
        await hass.async_block_till_done()

        assert bridge.redefinitions[LAMP] == {"name": "B"}
        assert entry.options["redefinitions"][LAMP] == {"name": "B"}

    async def test_device_sync_settings_are_applied_live(
        self, hass: HomeAssistant, entry: MockConfigEntry, session_spy: dict[str, int]
    ) -> None:
        bridge_before = entry.runtime_data.bridge
        result = await hass.config_entries.options.async_init(entry.entry_id)
        result = await hass.config_entries.options.async_configure(result["flow_id"], {"action": "advanced"})
        result = await hass.config_entries.options.async_configure(result["flow_id"], {"next_step_id": "device_sync"})
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"config_settle_delay": 12.0, "config_max_wait": 240.0}
        )
        assert result["type"] == "create_entry", result
        await hass.async_block_till_done()

        assert session_spy == {"reload": 0, "schedule_reload": 0, "mqtt_stop": 0}
        assert entry.runtime_data.bridge is bridge_before
        assert bridge_before._config_gate._settle_delay == 12.0
        assert bridge_before._config_gate._max_wait == 240.0

    async def test_a_change_the_bridge_cannot_take_live_still_reloads(
        self,
        hass: HomeAssistant,
        entry: MockConfigEntry,
        session_spy: dict[str, int],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Keys outside the hot-apply sets (connection settings) keep the full reload."""
        monkeypatch.setattr(cf, "HOT_APPLY_ENTITY_OPTION_KEYS", frozenset())
        bridge_before = entry.runtime_data.bridge

        await self._select_entities(hass, entry, [LAMP, PUMP])

        assert session_spy["schedule_reload"] == 1
        assert entry.state is ConfigEntryState.LOADED
        assert entry.runtime_data.bridge is not bridge_before
        assert entry.runtime_data.bridge.enabled_entity_ids == [LAMP, PUMP]


@pytest.mark.parametrize("apply_labels", [False, True])
async def test_single_meter_belongs_to_second_outlet_even_if_first_is_reviewed_alone(hass, admin, entry, apply_labels):
    registry = er.async_get(hass)
    device_id = registry.async_get(PUMP).device_id
    tag = lr.async_get(hass).async_create("Strip test").label_id
    for channel in ("strip_l1", "strip_l10"):
        outlet = registry.async_get_or_create(
            "switch",
            "test_devices",
            channel,
            suggested_object_id=channel,
            device_id=device_id,
            original_device_class="outlet",
        )
        registry.async_update_entity(outlet.entity_id, labels={tag})
        hass.states.async_set(outlet.entity_id, "on")
    meter = registry.async_get_or_create(
        "sensor",
        "test_devices",
        "strip_l10_power",
        suggested_object_id="strip_l10_power",
        device_id=device_id,
        original_device_class="power",
    ).entity_id
    if apply_labels:
        await _apply_rules(admin, [tag])
        assert entry.options[CONF_ENTITY_LINKS] == {"switch.strip_l10": {"power": meter}}
        return
    snapshot = await ok(admin, "list_selection")
    channels = {row["entity_id"]: row for row in snapshot["channels"]}
    first = channels["switch.strip_l1"]
    power = first["link_slots"]["power"]
    assert power["native"] == [meter]
    assert power["suggested"] is None
    assert power["suggestion_reason"] == "ambiguous"
    assert channels["switch.strip_l10"]["link_slots"]["power"]["suggested"] == meter
    # An explicit review may intentionally override the suggestion.
    await ok(
        admin,
        "add_selection",
        selection={"switch.strip_l1": first["revision"]},
        links={"switch.strip_l1": {meter: snapshot["companions"][meter]["revision"]}},
    )
    assert entry.options[CONF_ENTITY_LINKS]["switch.strip_l1"] == {"power": meter}


async def test_new_outlet_invalidates_previously_unambiguous_meter(hass, admin, entry):
    """An old preview cannot auto-assign a meter that is now shared by two outlets."""
    registry = er.async_get(hass)
    device_id = registry.async_get(PUMP).device_id
    meter = registry.async_get_or_create(
        "sensor",
        "test_devices",
        "common_power",
        suggested_object_id="common_power",
        device_id=device_id,
        original_device_class="power",
    ).entity_id
    snapshot = await ok(admin, "list_selection")
    pump = next(row for row in snapshot["channels"] if row["entity_id"] == PUMP)
    assert pump["link_slots"]["power"]["suggested"] == meter

    registry.async_get_or_create(
        "switch", "test_devices", "new_outlet", device_id=device_id, suggested_object_id="new_outlet"
    )
    result = await call(
        admin,
        "add_selection",
        selection={PUMP: pump["revision"]},
        links={PUMP: {meter: snapshot["companions"][meter]["revision"]}},
    )
    assert result["error"]["code"] == "selection_changed"
    assert entry.options[CONF_EXPOSED_ENTITIES] == [LAMP]
    assert PUMP not in entry.options.get(CONF_ENTITY_LINKS, {})
