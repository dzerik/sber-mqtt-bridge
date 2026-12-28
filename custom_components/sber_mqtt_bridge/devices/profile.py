"""C2C wire representation shared by HA profile adapters."""

from __future__ import annotations

from salute_mapper.capabilities import DeviceProfile, ServiceCall


def profile_parameters(profile: DeviceProfile[ServiceCall], declared: list[str]) -> dict[str, dict]:
    """Serialize options and limits after applying HA feature overrides."""
    features = set(declared)
    allowed = {
        key: {"type": "ENUM", "enum_values": {"values": list(options)}}
        for key, options in profile.choices.items()
        if key in features
    }
    for key, (low, high, step) in profile.limits.items():
        if key in features:
            allowed[key] = {
                "type": "INTEGER",
                "integer_values": {"min": str(low), "max": str(high), "step": str(step)},
            }
    return allowed
