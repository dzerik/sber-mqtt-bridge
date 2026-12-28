"""Restrict trace payloads to the public wire fields and a few service arguments."""

import json
from typing import Any

from ._values import clean_value, public_key

_FIELDS = frozenset(
    {
        "domain",
        "service",
        "service_data",
        "state",
        "attributes",
        "brightness",
        "color_temp_kelvin",
        "rgb_color",
        "hs_color",
        "temperature",
        "target_temp_high",
        "target_temp_low",
        "hvac_mode",
        "percentage",
        "position",
        "volume_level",
        "is_volume_muted",
        "mode",
        "on",
        "svc",
        "transition",
        "entity_id",
        "effect",
        "supported_color_modes",
        "color_mode",
    }
)


def _device(value: Any) -> dict[str, Any]:
    states = []
    if isinstance(value, dict) and isinstance(value.get("states"), list):
        states = [
            {"key": state["key"], "value": clean_value(state.get("value"))}
            for state in value["states"]
            if isinstance(state, dict) and public_key(state.get("key"))
        ]
    return {"states": states}


def trace_payload(payload: Any) -> Any:
    """Preserve the serialized type of a publish without storing the original packet."""
    if isinstance(payload, str):
        try:
            body = json.loads(payload)
        except (ValueError, RecursionError):
            return None
        if not isinstance(body, dict):
            return None
        return json.dumps(trace_payload(body), ensure_ascii=False)
    if not isinstance(payload, dict):
        return None
    devices = payload.get("devices")
    if isinstance(devices, dict):
        return {"devices": {eid: _device(body) for eid, body in devices.items() if public_key(eid)}}
    if "states" in payload:
        return _device(payload)
    if any(isinstance(v, dict) and "states" in v for v in payload.values()):
        return {
            entity_id: _device(device)
            for entity_id, device in payload.items()
            if public_key(entity_id) and isinstance(device, dict) and "states" in device
        }
    return clean_value(payload, _FIELDS)
