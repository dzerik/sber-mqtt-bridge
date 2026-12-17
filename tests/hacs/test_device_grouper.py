"""Unit tests for HaDeviceGrouper — the device-centric wizard classifier.

Tests use MagicMock'ed HA registries (device_registry / entity_registry /
area_registry) to isolate classification logic from the full HA runtime.
The mock pattern matches the one used in ``test_repairs_issues.py`` — patches
target the ``entity_registry`` module where the grouper lives.
"""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

from custom_components.sber_mqtt_bridge.device_grouper import (
    DeviceGroup,
    EntityRole,
    HaDeviceGrouper,
    effective_device_class,
    pick_role_match,
    shares_channel_prefix,
)

# ---------------------------------------------------------------------------
# Test fixtures — minimal HA registry stubs
# ---------------------------------------------------------------------------


def _make_device(
    device_id: str,
    *,
    name: str = "",
    name_by_user: str | None = None,
    manufacturer: str = "",
    model: str = "",
    area_id: str | None = None,
    disabled_by: str | None = None,
    identifiers: set | None = None,
) -> MagicMock:
    device = MagicMock()
    device.id = device_id
    device.name = name or device_id
    device.name_by_user = name_by_user
    device.manufacturer = manufacturer
    device.model = model
    device.area_id = area_id
    device.disabled_by = disabled_by
    device.identifiers = identifiers or set()
    return device


def _make_entity(
    entity_id: str,
    *,
    device_id: str | None = None,
    domain: str | None = None,
    original_device_class: str | None = None,
    device_class: str | None = None,
    name: str | None = None,
    original_name: str | None = None,
    area_id: str | None = None,
    disabled_by: str | None = None,
    hidden_by: str | None = None,
    entity_category: str | None = None,
    platform: str = "test",
    unique_id: str | None = None,
) -> MagicMock:
    entry = MagicMock()
    entry.entity_id = entity_id
    entry.domain = domain or entity_id.split(".")[0]
    entry.device_id = device_id
    entry.original_device_class = original_device_class
    # HA's user-facing "Show as" override.  None unless the user set it —
    # a bare MagicMock would be truthy and silently mask the real class.
    entry.device_class = device_class
    entry.name = name
    entry.original_name = original_name
    entry.area_id = area_id
    entry.disabled_by = disabled_by
    entry.hidden_by = hidden_by
    entry.entity_category = entity_category
    entry.platform = platform
    entry.unique_id = unique_id or entity_id
    return entry


def _make_area(area_id: str, name: str) -> MagicMock:
    area = MagicMock()
    area.id = area_id
    area.name = name
    return area


@pytest.fixture
def hass():
    return MagicMock()


@pytest.fixture
def mock_registries():
    """Patch the three HA registries at the device_grouper module level."""
    with (
        patch("custom_components.sber_mqtt_bridge.device_grouper.er") as mock_er,
        patch("custom_components.sber_mqtt_bridge.device_grouper.dr") as mock_dr,
        patch("custom_components.sber_mqtt_bridge.device_grouper.ar") as mock_ar,
    ):
        entity_reg = MagicMock()
        entity_reg.entities = {}
        mock_er.async_get.return_value = entity_reg
        device_reg = MagicMock()
        device_reg.devices = {}
        mock_dr.async_get.return_value = device_reg
        # async_get on device_reg returns from the devices dict
        device_reg.async_get.side_effect = lambda did: device_reg.devices.get(did)
        area_reg = MagicMock()
        area_reg._areas = {}
        area_reg.async_get_area.side_effect = lambda aid: area_reg._areas.get(aid)
        mock_ar.async_get.return_value = area_reg
        yield entity_reg, device_reg, area_reg


def _set_entities(entity_reg, entries):
    entity_reg.entities = {e.entity_id: e for e in entries}


def _set_devices(device_reg, devices):
    device_reg.devices = {d.id: d for d in devices}
    device_reg.async_get.side_effect = lambda did: device_reg.devices.get(did)


def _set_areas(area_reg, areas):
    area_reg._areas = {a.id: a for a in areas}
    area_reg.async_get_area.side_effect = lambda aid: area_reg._areas.get(aid)


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


class TestEmptyRegistry:
    def test_empty_returns_empty_list(self, hass, mock_registries):
        grouper = HaDeviceGrouper(hass)
        assert grouper.list_for_category("light") == []

    def test_unknown_category_returns_empty(self, hass, mock_registries):
        grouper = HaDeviceGrouper(hass)
        assert grouper.list_for_category("nonexistent_xyz") == []


def test_wizard_uses_public_lookup_without_registry_mapping(hass, mock_registries):
    """Do not trigger HA's deprecation checks for every entity in the registry."""
    entities, devices, _ = mock_registries
    by_id = {"dev1": _make_device("dev1", name="Relay"), "off": _make_device("off", disabled_by="user")}
    devices.async_get.side_effect = by_id.get
    del devices.devices
    _set_entities(
        entities,
        [
            _make_entity("switch.left", device_id="dev1"),
            _make_entity("switch.right", device_id="dev1"),
            _make_entity("switch.disabled", device_id="off"),
        ],
    )

    groups = HaDeviceGrouper(hass).list_for_category("relay")

    assert [group.device_id for group in groups] == ["dev1"]


def test_input_boolean_without_device_is_available_in_both_categories(hass, mock_registries):
    """Helpers are selectable without inventing a physical HA device."""
    entity_reg, _, _ = mock_registries
    entity_id = "input_boolean.guest_mode"
    _set_entities(entity_reg, [_make_entity(entity_id, original_name="Guest mode", platform="input_boolean")])
    hass.states.get.return_value = None
    grouper = HaDeviceGrouper(hass)

    for category in ("relay", "scenario_button"):
        groups = grouper.list_for_category(category)
        assert len(groups) == 1
        assert groups[0].primary.entity_id == entity_id
        assert groups[0].name == "Guest mode"


class TestLightDevices:
    def test_single_light_device_with_battery_signal(self, hass, mock_registries):
        entity_reg, device_reg, area_reg = mock_registries
        device = _make_device(
            "dev_lamp",
            name="Living Room Lamp",
            manufacturer="IKEA",
            model="TRADFRI bulb E27",
            area_id="living_room",
        )
        _set_devices(device_reg, [device])
        _set_areas(area_reg, [_make_area("living_room", "Living Room")])
        _set_entities(
            entity_reg,
            [
                _make_entity(
                    "light.living_room_lamp",
                    device_id="dev_lamp",
                    original_name="Lamp",
                ),
                _make_entity(
                    "sensor.living_room_lamp_battery",
                    device_id="dev_lamp",
                    original_device_class="battery",
                    original_name="Battery",
                ),
                _make_entity(
                    "sensor.living_room_lamp_signal",
                    device_id="dev_lamp",
                    original_device_class="signal_strength",
                    original_name="Signal",
                ),
            ],
        )

        grouper = HaDeviceGrouper(hass)
        result = grouper.list_for_category("light")
        assert len(result) == 1
        group = result[0]
        assert isinstance(group, DeviceGroup)
        assert group.device_id == "dev_lamp"
        assert group.name == "Living Room Lamp"
        assert group.manufacturer == "IKEA"
        assert group.model == "TRADFRI bulb E27"
        assert group.area == "Living Room"
        assert group.primary.entity_id == "light.living_room_lamp"
        assert group.primary.role == EntityRole.PRIMARY
        # LightEntity.LINKABLE_ROLES = SENSOR_LINK_ROLES, so battery + signal
        # are correctly classified as linked_native.
        assert len(group.linked_native) == 2
        assert {e.link_role for e in group.linked_native} == {"battery", "signal_strength"}
        assert len(group.unsupported) == 0

    def test_no_light_devices_returns_empty(self, hass, mock_registries):
        entity_reg, device_reg, _ = mock_registries
        device = _make_device("dev_switch")
        _set_devices(device_reg, [device])
        _set_entities(
            entity_reg,
            [_make_entity("switch.something", device_id="dev_switch")],
        )
        grouper = HaDeviceGrouper(hass)
        assert grouper.list_for_category("light") == []

    def test_device_without_any_entity_excluded(self, hass, mock_registries):
        _, device_reg, _ = mock_registries
        _set_devices(device_reg, [_make_device("empty_dev")])
        grouper = HaDeviceGrouper(hass)
        assert grouper.list_for_category("light") == []


class TestCurtainDevices:
    """CurtainEntity.LINKABLE_ROLES = SENSOR_LINK_ROLES — proper linking works."""

    def test_curtain_with_native_battery_signal(self, hass, mock_registries):
        entity_reg, device_reg, _area_reg = mock_registries
        _set_devices(device_reg, [_make_device("curt_dev", name="Curtain")])
        _set_entities(
            entity_reg,
            [
                _make_entity("cover.curtain", device_id="curt_dev"),
                _make_entity(
                    "sensor.curtain_battery",
                    device_id="curt_dev",
                    original_device_class="battery",
                ),
                _make_entity(
                    "sensor.curtain_signal",
                    device_id="curt_dev",
                    original_device_class="signal_strength",
                ),
                _make_entity(
                    "update.curtain_firmware",
                    device_id="curt_dev",
                ),
            ],
        )
        grouper = HaDeviceGrouper(hass)
        result = grouper.list_for_category("curtain")
        assert len(result) == 1
        group = result[0]
        assert group.primary.entity_id == "cover.curtain"
        native_ids = {e.entity_id for e in group.linked_native}
        assert native_ids == {
            "sensor.curtain_battery",
            "sensor.curtain_signal",
        }
        for linked in group.linked_native:
            assert linked.preselected is True
            assert linked.role == EntityRole.LINKED_NATIVE
        assert len(group.unsupported) == 1
        assert group.unsupported[0].entity_id == "update.curtain_firmware"


class TestPrimaryAlternatives:
    def test_two_switches_on_one_device(self, hass, mock_registries):
        """Xiaomi-style device with two switches: one primary + one alternative."""
        entity_reg, device_reg, _ = mock_registries
        _set_devices(device_reg, [_make_device("gw_dev", name="Gateway")])
        _set_entities(
            entity_reg,
            [
                _make_entity("switch.gw_relay1", device_id="gw_dev"),
                _make_entity("switch.gw_relay2", device_id="gw_dev"),
            ],
        )
        grouper = HaDeviceGrouper(hass)
        result = grouper.list_for_category("relay")
        assert len(result) == 1
        group = result[0]
        assert group.primary.entity_id == "switch.gw_relay1"
        assert len(group.primary_alternatives) == 1
        assert group.primary_alternatives[0].entity_id == "switch.gw_relay2"
        assert group.already_exposed is False

    def test_alternatives_not_duplicated_in_unsupported(self, hass, mock_registries):
        """Multi-channel switches must NOT also leak into the 'Not usable' bucket."""
        entity_reg, device_reg, _ = mock_registries
        _set_devices(device_reg, [_make_device("strip", name="PowerStrip")])
        _set_entities(
            entity_reg,
            [
                _make_entity("switch.strip_no1", device_id="strip"),
                _make_entity("switch.strip_no2", device_id="strip"),
                _make_entity("switch.strip_no3", device_id="strip"),
            ],
        )
        grouper = HaDeviceGrouper(hass)
        result = grouper.list_for_category("relay")
        assert len(result) == 1
        group = result[0]
        unsupported_ids = {entity.entity_id for entity in group.unsupported}
        alt_ids = {entity.entity_id for entity in group.primary_alternatives}
        assert alt_ids == {"switch.strip_no2", "switch.strip_no3"}
        assert unsupported_ids.isdisjoint(alt_ids)

    def test_already_exposed_channels_filtered_from_primaries(self, hass, mock_registries):
        """After adding socket #1, the wizard surfaces #2..#5 and stays selectable."""
        entity_reg, device_reg, _ = mock_registries
        _set_devices(device_reg, [_make_device("strip", name="PowerStrip")])
        _set_entities(
            entity_reg,
            [_make_entity(f"switch.strip_no{i}", device_id="strip") for i in range(1, 6)],
        )
        exposed = {"switch.strip_no1"}
        grouper = HaDeviceGrouper(hass, exposed_ids=exposed)
        result = grouper.list_for_category("relay")
        assert len(result) == 1
        group = result[0]
        assert group.primary.entity_id == "switch.strip_no2"
        assert [a.entity_id for a in group.primary_alternatives] == [
            "switch.strip_no3",
            "switch.strip_no4",
            "switch.strip_no5",
        ]
        assert group.already_exposed is False  # still has 4 channels left to add

    def test_all_channels_exposed_marks_device_done(self, hass, mock_registries):
        """When every channel is already added, the device card flags as exposed."""
        entity_reg, device_reg, _ = mock_registries
        _set_devices(device_reg, [_make_device("strip", name="PowerStrip")])
        _set_entities(
            entity_reg,
            [
                _make_entity("switch.strip_no1", device_id="strip"),
                _make_entity("switch.strip_no2", device_id="strip"),
            ],
        )
        exposed = {"switch.strip_no1", "switch.strip_no2"}
        grouper = HaDeviceGrouper(hass, exposed_ids=exposed)
        result = grouper.list_for_category("relay")
        assert len(result) == 1
        assert result[0].already_exposed is True


class TestDisabledHiddenEntities:
    def test_disabled_entity_skipped_entirely(self, hass, mock_registries):
        entity_reg, device_reg, _ = mock_registries
        _set_devices(device_reg, [_make_device("dev1")])
        _set_entities(
            entity_reg,
            [
                _make_entity("light.good", device_id="dev1"),
                _make_entity(
                    "sensor.disabled_battery",
                    device_id="dev1",
                    original_device_class="battery",
                    disabled_by="user",
                ),
            ],
        )
        grouper = HaDeviceGrouper(hass)
        result = grouper.list_for_category("light")
        assert len(result) == 1
        # Disabled battery entity must not appear anywhere
        all_entity_ids = {result[0].primary.entity_id}
        all_entity_ids.update(e.entity_id for e in result[0].linked_native)
        all_entity_ids.update(e.entity_id for e in result[0].linked_compatible)
        all_entity_ids.update(e.entity_id for e in result[0].unsupported)
        assert "sensor.disabled_battery" not in all_entity_ids

    def test_disabled_device_skipped(self, hass, mock_registries):
        entity_reg, device_reg, _ = mock_registries
        _set_devices(
            device_reg,
            [_make_device("dev1", disabled_by="user")],
        )
        _set_entities(
            entity_reg,
            [_make_entity("light.bulb", device_id="dev1")],
        )
        grouper = HaDeviceGrouper(hass)
        assert grouper.list_for_category("light") == []


class TestCrossDeviceLinks:
    def test_cross_device_battery_added_to_linked_compatible(self, hass, mock_registries):
        entity_reg, device_reg, _ = mock_registries
        _set_devices(
            device_reg,
            [
                _make_device("curt_dev", name="Curtain"),
                _make_device("orphan_dev", name="Orphan Battery"),
            ],
        )
        _set_entities(
            entity_reg,
            [
                _make_entity("cover.curtain", device_id="curt_dev"),
                _make_entity(
                    "sensor.orphan_battery",
                    device_id="orphan_dev",
                    original_device_class="battery",
                ),
            ],
        )
        grouper = HaDeviceGrouper(hass)
        result = grouper.list_for_category("curtain")
        assert len(result) == 1
        group = result[0]
        assert len(group.linked_compatible) == 1
        comp = group.linked_compatible[0]
        assert comp.entity_id == "sensor.orphan_battery"
        assert comp.is_cross_device is True
        assert comp.origin_device_id == "orphan_dev"
        assert comp.origin_device_name == "Orphan Battery"
        assert comp.preselected is False

    def test_two_cross_device_candidates_for_same_role_both_offered(self, hass, mock_registries):
        """Every device carrying the role must be offered, not just the first.

        Guards the role index built once per ``list_for_category``: an
        index that stores a single entry per role would silently hide the
        second battery sensor from the wizard.
        """
        entity_reg, device_reg, _ = mock_registries
        _set_devices(
            device_reg,
            [
                _make_device("curt_dev", name="Curtain"),
                _make_device("batt_dev_a", name="Battery A"),
                _make_device("batt_dev_b", name="Battery B"),
            ],
        )
        _set_entities(
            entity_reg,
            [
                _make_entity("cover.curtain", device_id="curt_dev"),
                _make_entity("sensor.b1", device_id="batt_dev_a", original_device_class="battery"),
                _make_entity("sensor.b2", device_id="batt_dev_b", original_device_class="battery"),
            ],
        )
        grouper = HaDeviceGrouper(hass)
        group = grouper.list_for_category("curtain")[0]

        assert [e.entity_id for e in group.linked_compatible] == ["sensor.b1", "sensor.b2"]
        assert {e.link_role for e in group.linked_compatible} == {"battery"}
        assert [e.origin_device_name for e in group.linked_compatible] == ["Battery A", "Battery B"]

    def test_cross_device_candidate_from_disabled_device_is_hidden(self, hass, mock_registries):
        """Sensors of a disabled device must never be proposed for linking."""
        entity_reg, device_reg, _ = mock_registries
        _set_devices(
            device_reg,
            [
                _make_device("curt_dev", name="Curtain"),
                _make_device("dead_dev", name="Dead", disabled_by="user"),
            ],
        )
        _set_entities(
            entity_reg,
            [
                _make_entity("cover.curtain", device_id="curt_dev"),
                _make_entity("sensor.dead_battery", device_id="dead_dev", original_device_class="battery"),
            ],
        )
        grouper = HaDeviceGrouper(hass)
        group = grouper.list_for_category("curtain")[0]

        assert group.linked_compatible == []

    def test_own_device_entity_never_appears_as_cross_device(self, hass, mock_registries):
        """An alternative primary of the same device is not a "compatible" link.

        ``sensor.pm25`` matches the ``sensor_air`` category (so it is an
        alternative primary and is excluded from the native sibling pass)
        *and* resolves to the ``pm25`` link role accepted by
        ``SensorAirEntity`` — exactly the shape that leaks into
        ``linked_compatible`` when the own-device check is dropped.
        """
        entity_reg, device_reg, _ = mock_registries
        _set_devices(device_reg, [_make_device("air_dev", name="Air Monitor")])
        _set_entities(
            entity_reg,
            [
                _make_entity("sensor.co2", device_id="air_dev", original_device_class="carbon_dioxide"),
                _make_entity("sensor.pm25", device_id="air_dev", original_device_class="pm25"),
            ],
        )
        grouper = HaDeviceGrouper(hass)
        group = grouper.list_for_category("sensor_air")[0]

        assert group.primary.entity_id == "sensor.co2"
        assert [e.entity_id for e in group.primary_alternatives] == ["sensor.pm25"]
        assert group.linked_compatible == []
        assert all(not e.is_cross_device for e in group.linked_native)

    def test_cross_device_skipped_when_native_fills_role(self, hass, mock_registries):
        entity_reg, device_reg, _ = mock_registries
        _set_devices(
            device_reg,
            [
                _make_device("curt_dev"),
                _make_device("orphan_dev"),
            ],
        )
        _set_entities(
            entity_reg,
            [
                _make_entity("cover.curtain", device_id="curt_dev"),
                _make_entity(
                    "sensor.curtain_battery",
                    device_id="curt_dev",
                    original_device_class="battery",
                ),
                _make_entity(
                    "sensor.orphan_battery",
                    device_id="orphan_dev",
                    original_device_class="battery",
                ),
            ],
        )
        grouper = HaDeviceGrouper(hass)
        result = grouper.list_for_category("curtain")
        group = result[0]
        assert len(group.linked_native) == 1
        assert group.linked_native[0].entity_id == "sensor.curtain_battery"
        assert len(group.linked_compatible) == 0


class TestAlreadyExposed:
    def test_primary_already_exposed_sets_flag(self, hass, mock_registries):
        entity_reg, device_reg, _ = mock_registries
        _set_devices(device_reg, [_make_device("dev1")])
        _set_entities(
            entity_reg,
            [_make_entity("light.bulb", device_id="dev1")],
        )
        grouper = HaDeviceGrouper(hass, exposed_ids={"light.bulb"})
        result = grouper.list_for_category("light")
        assert result[0].already_exposed is True
        assert result[0].primary.already_exposed is True


class TestAreaResolution:
    def test_entity_area_beats_device_area(self, hass, mock_registries):
        entity_reg, device_reg, area_reg = mock_registries
        _set_devices(
            device_reg,
            [_make_device("dev1", area_id="kitchen")],
        )
        _set_areas(
            area_reg,
            [
                _make_area("kitchen", "Kitchen"),
                _make_area("bedroom", "Bedroom"),
            ],
        )
        _set_entities(
            entity_reg,
            [
                _make_entity(
                    "light.bulb",
                    device_id="dev1",
                    area_id="bedroom",
                )
            ],
        )
        grouper = HaDeviceGrouper(hass)
        result = grouper.list_for_category("light")
        assert result[0].area == "Kitchen"  # group-level uses device.area_id
        # Primary's own area resolves via entity area_id first
        assert result[0].primary.area == "Bedroom"

    def test_no_area_returns_empty_string(self, hass, mock_registries):
        entity_reg, device_reg, _ = mock_registries
        _set_devices(device_reg, [_make_device("dev1")])
        _set_entities(
            entity_reg,
            [_make_entity("light.bulb", device_id="dev1")],
        )
        grouper = HaDeviceGrouper(hass)
        result = grouper.list_for_category("light")
        assert result[0].area == ""


class TestFriendlyNameFallback:
    def test_friendly_name_fallback_chain(self, hass, mock_registries):
        entity_reg, device_reg, _ = mock_registries
        _set_devices(device_reg, [_make_device("dev1")])
        _set_entities(
            entity_reg,
            [
                _make_entity(
                    "light.bulb",
                    device_id="dev1",
                    name=None,
                    original_name="Original Name",
                ),
            ],
        )
        grouper = HaDeviceGrouper(hass)
        result = grouper.list_for_category("light")
        assert result[0].primary.friendly_name == "Original Name"

    def test_name_overrides_original_name(self, hass, mock_registries):
        entity_reg, device_reg, _ = mock_registries
        _set_devices(device_reg, [_make_device("dev1")])
        _set_entities(
            entity_reg,
            [
                _make_entity(
                    "light.bulb",
                    device_id="dev1",
                    name="Custom Name",
                    original_name="Original Name",
                ),
            ],
        )
        grouper = HaDeviceGrouper(hass)
        result = grouper.list_for_category("light")
        assert result[0].primary.friendly_name == "Custom Name"

    def test_entity_id_fallback_when_names_missing(self, hass, mock_registries):
        entity_reg, device_reg, _ = mock_registries
        _set_devices(device_reg, [_make_device("dev1")])
        _set_entities(
            entity_reg,
            [_make_entity("light.bulb", device_id="dev1")],
        )
        grouper = HaDeviceGrouper(hass)
        result = grouper.list_for_category("light")
        assert result[0].primary.friendly_name == "light.bulb"


class TestDeviceNamePriority:
    def test_name_by_user_wins_over_name(self, hass, mock_registries):
        entity_reg, device_reg, _ = mock_registries
        _set_devices(
            device_reg,
            [_make_device("dev1", name="Auto Name", name_by_user="User Name")],
        )
        _set_entities(
            entity_reg,
            [_make_entity("light.bulb", device_id="dev1")],
        )
        grouper = HaDeviceGrouper(hass)
        result = grouper.list_for_category("light")
        assert result[0].name == "User Name"


class TestMultipleNativeSameRole:
    def test_two_native_temperature_sensors(self, hass, mock_registries):
        """Both temperature sensors should appear in linked_native."""
        entity_reg, device_reg, _ = mock_registries
        _set_devices(device_reg, [_make_device("temp_dev")])
        # sensor_temp primary won't accept temperature role (it IS the temp),
        # so use climate as primary to test multiple temperatures as links
        _set_entities(
            entity_reg,
            [
                _make_entity("climate.thermostat", device_id="temp_dev"),
                _make_entity(
                    "sensor.temp_indoor",
                    device_id="temp_dev",
                    original_device_class="temperature",
                ),
                _make_entity(
                    "sensor.temp_outdoor",
                    device_id="temp_dev",
                    original_device_class="temperature",
                ),
            ],
        )
        grouper = HaDeviceGrouper(hass)
        result = grouper.list_for_category("hvac_ac")
        assert len(result) == 1
        group = result[0]
        assert group.primary.entity_id == "climate.thermostat"
        # ClimateEntity.LINKABLE_ROLES = (ROLE_TEMPERATURE,), so both temps
        # should land in linked_native.
        temp_ids = {e.entity_id for e in group.linked_native if e.link_role == "temperature"}
        assert temp_ids == {"sensor.temp_indoor", "sensor.temp_outdoor"}

    def test_only_one_candidate_per_role_is_preselected(self, hass, mock_registries):
        """Роль держит ровно одну сущность — галочка тоже должна быть одна.

        Если отметить оба датчика, ``add_ha_device`` откажет с
        ``role_conflict`` и пользователь не сможет добавить устройство
        вообще; а если бы бэкенд молча взял «первый попавшийся» — в Сбер
        поехала бы уличная температура вместо комнатной.  Имена здесь
        одинаково далеки от имени примари, поэтому угадывать нечего:
        не отмечаем ничего и оставляем выбор человеку.
        """
        entity_reg, device_reg, _ = mock_registries
        _set_devices(device_reg, [_make_device("temp_dev")])
        _set_entities(
            entity_reg,
            [
                _make_entity("climate.thermostat", device_id="temp_dev"),
                _make_entity("sensor.temp_indoor", device_id="temp_dev", original_device_class="temperature"),
                _make_entity("sensor.temp_outdoor", device_id="temp_dev", original_device_class="temperature"),
            ],
        )
        group = HaDeviceGrouper(hass).list_for_category("hvac_ac")[0]

        assert [e.entity_id for e in group.linked_native if e.preselected] == []

    def test_channel_named_candidate_wins_the_preselection(self, hass, mock_registries):
        """Из двух кандидатов выбираем тот, что назван по имени примари.

        Так интеграции именуют многоканальные устройства
        (``climate.floor_bath`` ↔ ``sensor.floor_bath_temperature``).
        Упадёт — на многоканальном устройстве мастер перестанет
        предлагать вообще что-либо, и связи придётся ставить руками.
        """
        entity_reg, device_reg, _ = mock_registries
        _set_devices(device_reg, [_make_device("floor_dev")])
        _set_entities(
            entity_reg,
            [
                _make_entity("climate.floor_bath", device_id="floor_dev"),
                _make_entity(
                    "sensor.floor_bath_temperature",
                    device_id="floor_dev",
                    original_device_class="temperature",
                ),
                _make_entity(
                    "sensor.floor_hall_temperature",
                    device_id="floor_dev",
                    original_device_class="temperature",
                ),
            ],
        )
        group = HaDeviceGrouper(hass).list_for_category("hvac_ac")[0]

        assert [e.entity_id for e in group.linked_native if e.preselected] == ["sensor.floor_bath_temperature"]


class TestPreviewForCategory:
    def test_preview_known_device(self, hass, mock_registries):
        entity_reg, device_reg, _ = mock_registries
        _set_devices(device_reg, [_make_device("dev1", name="Lamp")])
        _set_entities(
            entity_reg,
            [_make_entity("light.lamp", device_id="dev1")],
        )
        grouper = HaDeviceGrouper(hass)
        preview = grouper.preview_for_category("dev1", "light")
        assert preview is not None
        assert preview.primary.entity_id == "light.lamp"

    def test_preview_includes_cross_device_links(self, hass, mock_registries):
        """Single-device preview must offer the same cross-device links as the list."""
        entity_reg, device_reg, _ = mock_registries
        _set_devices(
            device_reg,
            [
                _make_device("curt_dev", name="Curtain"),
                _make_device("batt_dev", name="Battery Puck"),
            ],
        )
        _set_entities(
            entity_reg,
            [
                _make_entity("cover.curtain", device_id="curt_dev"),
                _make_entity("sensor.b1", device_id="batt_dev", original_device_class="battery"),
            ],
        )
        grouper = HaDeviceGrouper(hass)
        preview = grouper.preview_for_category("curt_dev", "curtain")

        assert preview is not None
        assert [e.entity_id for e in preview.linked_compatible] == ["sensor.b1"]
        assert preview.linked_compatible[0].is_cross_device is True
        assert preview.linked_compatible[0].origin_device_id == "batt_dev"
        # Parity with the list endpoint — the wizard must not change its
        # offer when the UI re-fetches a single card.
        listed = grouper.list_for_category("curtain")[0]
        assert [e.entity_id for e in listed.linked_compatible] == [e.entity_id for e in preview.linked_compatible]

    def test_preview_honours_the_requested_primary(self, hass, mock_registries):
        """Превью отвечает про тот канал, про который спросили.

        На многоканальном устройстве (колодка розеток, двухклавишный
        выключатель) без этого превью описывает первый попавшийся канал.
        Упадёт — диалог связей второй розетки покажет сенсоры первой.
        """
        entity_reg, device_reg, _ = mock_registries
        _set_devices(device_reg, [_make_device("strip_dev", name="Strip")])
        _set_entities(
            entity_reg,
            [
                _make_entity("switch.strip_l1", device_id="strip_dev", original_device_class="outlet"),
                _make_entity("switch.strip_l2", device_id="strip_dev", original_device_class="outlet"),
            ],
        )
        grouper = HaDeviceGrouper(hass)

        assert grouper.preview_for_category("strip_dev", "socket").primary.entity_id == "switch.strip_l1"
        pinned = grouper.preview_for_category("strip_dev", "socket", primary_entity_id="switch.strip_l2")
        assert pinned.primary.entity_id == "switch.strip_l2"
        assert [e.entity_id for e in pinned.primary_alternatives] == ["switch.strip_l1"]

    def test_preview_unknown_device_returns_none(self, hass, mock_registries):
        _, device_reg, _ = mock_registries
        _set_devices(device_reg, [])
        grouper = HaDeviceGrouper(hass)
        assert grouper.preview_for_category("missing_id", "light") is None

    def test_preview_wrong_category_returns_none(self, hass, mock_registries):
        entity_reg, device_reg, _ = mock_registries
        _set_devices(device_reg, [_make_device("dev1")])
        _set_entities(
            entity_reg,
            [_make_entity("light.lamp", device_id="dev1")],
        )
        grouper = HaDeviceGrouper(hass)
        # Looking for a climate device when only a light exists
        assert grouper.preview_for_category("dev1", "hvac_ac") is None


class TestSerialization:
    def test_device_group_to_dict_shape(self, hass, mock_registries):
        entity_reg, device_reg, _ = mock_registries
        _set_devices(device_reg, [_make_device("dev1", name="Lamp")])
        _set_entities(
            entity_reg,
            [_make_entity("light.lamp", device_id="dev1")],
        )
        grouper = HaDeviceGrouper(hass)
        result = grouper.list_for_category("light")
        payload = result[0].to_dict()
        assert set(payload.keys()) == {
            "device_id",
            "name",
            "manufacturer",
            "model",
            "area",
            "identifiers",
            "already_exposed",
            "primary",
            "primary_alternatives",
            "linked_native",
            "linked_compatible",
            "unsupported",
            "accepted_roles",
        }
        # Панель строит по нему шаг выбора связанных сенсоров — в т.ч.
        # пустые слоты ролей, под которые кандидатов не нашлось.
        assert payload["accepted_roles"] == ["battery", "battery_low", "signal_strength"]
        assert isinstance(payload["primary"], dict)
        assert payload["primary"]["role"] == "primary"
        assert payload["primary"]["entity_id"] == "light.lamp"

    def test_grouped_entity_to_dict_shape(self, hass, mock_registries):
        entity_reg, device_reg, _ = mock_registries
        _set_devices(device_reg, [_make_device("dev1")])
        _set_entities(
            entity_reg,
            [_make_entity("light.lamp", device_id="dev1")],
        )
        grouper = HaDeviceGrouper(hass)
        result = grouper.list_for_category("light")
        primary_dict = result[0].primary.to_dict()
        assert set(primary_dict.keys()) == {
            "entity_id",
            "domain",
            "device_class",
            "friendly_name",
            "area",
            "role",
            "sber_category",
            "link_role",
            "is_cross_device",
            "origin_device_id",
            "origin_device_name",
            "already_exposed",
            "preselected",
        }


class TestSorting:
    def test_sorted_by_exposed_then_area_then_name(self, hass, mock_registries):
        entity_reg, device_reg, area_reg = mock_registries
        _set_devices(
            device_reg,
            [
                _make_device("dev_a", name="Alpha", area_id="liv"),
                _make_device("dev_b", name="Bravo", area_id="bed"),
                _make_device("dev_c", name="Charlie", area_id="liv"),
            ],
        )
        _set_areas(
            area_reg,
            [_make_area("liv", "Living Room"), _make_area("bed", "Bedroom")],
        )
        _set_entities(
            entity_reg,
            [
                _make_entity("light.a", device_id="dev_a"),
                _make_entity("light.b", device_id="dev_b"),
                _make_entity("light.c", device_id="dev_c"),
            ],
        )
        # Expose Alpha — should drop to bottom
        grouper = HaDeviceGrouper(hass, exposed_ids={"light.a"})
        result = grouper.list_for_category("light")
        names = [g.name for g in result]
        # Bedroom (Bravo), Living Room (Charlie), then exposed Alpha last
        assert names == ["Bravo", "Charlie", "Alpha"]


class TestEffectiveDeviceClass:
    """HA's per-entity "Show as" override must steer categorisation.

    Issues #50/#51: a user marks a cover as *Garage* (or converts a switch to
    a cover via the built-in Switch-as-X helper and then marks it) expecting
    it to land in the Sber ``gate`` category.  HA stores that choice in
    ``RegistryEntry.device_class`` while ``original_device_class`` keeps
    whatever the integration reported — reading only the latter ignored the
    user entirely.
    """

    def test_user_override_wins_over_integration_value(self) -> None:
        entry = _make_entity("cover.shutter", original_device_class="shutter", device_class="garage")
        assert effective_device_class(entry) == "garage"

    def test_falls_back_to_integration_value(self) -> None:
        entry = _make_entity("cover.shutter", original_device_class="shutter")
        assert effective_device_class(entry) == "shutter"

    def test_empty_when_neither_is_set(self) -> None:
        assert effective_device_class(_make_entity("cover.plain")) == ""

    def test_override_moves_the_device_into_the_gate_category(self, hass: MagicMock) -> None:
        """End-to-end through the wizard: the override decides the category."""
        with (
            patch("custom_components.sber_mqtt_bridge.device_grouper.er.async_get") as er_get,
            patch("custom_components.sber_mqtt_bridge.device_grouper.dr.async_get") as dr_get,
            patch("custom_components.sber_mqtt_bridge.device_grouper.ar.async_get") as ar_get,
        ):
            entity_reg, device_reg, area_reg = er_get.return_value, dr_get.return_value, ar_get.return_value
            _set_devices(device_reg, [_make_device("dev_gate", name="Garage door")])
            _set_areas(area_reg, [])
            _set_entities(
                entity_reg,
                [
                    _make_entity(
                        "cover.garage",
                        device_id="dev_gate",
                        original_device_class="shutter",
                        device_class="garage",
                        original_name="Garage",
                    )
                ],
            )

            grouper = HaDeviceGrouper(hass)
            in_gate = [g.device_id for g in grouper.list_for_category("gate")]
            in_blind = [g.device_id for g in grouper.list_for_category("window_blind")]

        assert in_gate == ["dev_gate"], "the override must place the device under gate"
        assert in_blind == [], "and take it out of the category its integration reported"


class TestChannelPrefixHelpers:
    """Защитные ветки хелперов, решающих «чей это сенсор».

    Оба хелпера вызываются на каждом кандидате каждой карточки мастера,
    поэтому любое исключение здесь роняет весь шаг «выберите устройство»,
    а не одну строку.
    """

    def test_entity_id_without_a_domain_never_matches(self) -> None:
        """Битый ``entity_id`` не должен считаться «своим каналом».

        В реестр HA такое не попадает, но сюда приходят и значения из
        сохранённых опций записи, которые пользователь мог править
        руками.  Упадёт (или начнёт возвращать True) — примари с пустым
        object_id совпадёт с любым сенсором дома, и мастер предвыберет
        случайный.
        """
        assert shares_channel_prefix("brokenid", "sensor.plug_power") is False

    def test_own_entity_and_channel_suffix_match(self) -> None:
        """Совпадение имени и суффикс канала — это «свой» сенсор."""
        assert shares_channel_prefix("switch.strip_l1", "sensor.strip_l1_power") is True
        assert shares_channel_prefix("switch.strip_l1", "sensor.strip_l2_power") is False

    def test_no_candidates_means_no_preselection(self) -> None:
        """Пустой список кандидатов — не ошибка, а «нечего предлагать».

        Так выглядит роль, под которую в устройстве нет ни одной
        сущности (например, у розетки отключён сенсор напряжения).
        Упадёт — построение карточки такого устройства сломается
        исключением вместо пустого слота роли.
        """
        assert pick_role_match("switch.plug", []) is None
