"""Copy only diagnostic fields, never raw packets or arbitrary attributes."""

import re
from typing import Any

_VALUE_FIELDS = frozenset(
    {
        "type",
        "string_value",
        "integer_value",
        "float_value",
        "bool_value",
        "enum_value",
        "color_value",
        "colour_value",
        "schedule_value",
        "hue",
        "saturation",
        "brightness",
        "h",
        "s",
        "v",
        "days",
        "events",
        "time",
        "value_type",
        "target_value",
    }
)
_PRIVATE = re.compile(
    r"password|passwd|secret|token|credential|authorization|cookie|bearer\s|api[_-]?key|"
    r"private[_-]?key|session[_-]?id|(?:^|[_-])(?:pin|ssid|login|pwd)(?:$|[_-])|://",
    re.I,
)


def public_key(key: Any) -> bool:
    return isinstance(key, str) and bool(key) and not _PRIVATE.search(key)


def clean_value(value: Any, fields: frozenset[str] = _VALUE_FIELDS) -> Any:
    if isinstance(value, dict):
        return {k: clean_value(v, fields) for k, v in value.items() if k in fields}
    if isinstance(value, (list, tuple)):
        return [clean_value(v, fields) for v in value]
    if isinstance(value, str):
        return "[redacted]" if _PRIVATE.search(value) else value
    return value if isinstance(value, (int, float, bool)) else None


def safe_error(error: str | None) -> str | None:
    if error is None:
        return None
    if _PRIVATE.search(error):
        return "[redacted]"
    return error[:256]


def redacted(value: Any) -> bool:
    """A redaction marker is not evidence that the underlying values agree."""
    if isinstance(value, dict):
        return any(redacted(item) for item in value.values())
    if isinstance(value, list):
        return any(redacted(item) for item in value)
    return bool(value == "[redacted]")
