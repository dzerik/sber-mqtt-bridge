"""Defaults applied only when a user first selects a channel for export."""

from collections.abc import Mapping
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er

from .const import CONF_ENTITY_OPTIONS, CONF_ENTITY_TYPE_OVERRIDES, CONF_EXPOSED_ENTITIES
from .devices.sensor_temp import SENSOR_TEMP_OPTION_TEMP_UNIT_VIEW, SensorTempEntity
from .sber_entity_map import build_probe_entity


def apply_new_sensor_defaults(hass: HomeAssistant, previous: Mapping[str, Any], options: dict[str, Any]) -> None:
    """Omit switchable displays on new thermometers without changing existing model IDs.

    Args:
        hass: Home Assistant instance with the registry used by the wizard.
        previous: Saved options before selecting new channels.
        options: Pending selection to update without mutating saved nested dictionaries.
    """
    added = set(options.get(CONF_EXPOSED_ENTITIES, ())).difference(previous.get(CONF_EXPOSED_ENTITIES, ()))
    overrides = options.get(CONF_ENTITY_TYPE_OVERRIDES, {})
    configured = dict(options.get(CONF_ENTITY_OPTIONS, {}))
    for eid in added:
        if not eid.startswith("sensor.") or SENSOR_TEMP_OPTION_TEMP_UNIT_VIEW in configured.get(eid, {}):
            continue
        item = er.async_get(hass).async_get(eid)
        if item and isinstance(build_probe_entity(item, overrides.get(eid), hass=hass), SensorTempEntity):
            configured[eid] = {**configured.get(eid, {}), SENSOR_TEMP_OPTION_TEMP_UNIT_VIEW: False}
            options[CONF_ENTITY_OPTIONS] = configured
