"""Separate saved export choices from devices currently allowed to publish."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from .const import CONF_EXPOSED_ENTITIES, CONF_PAUSED_ENTITIES


def active_entity_ids(options: Mapping[str, Any], fallback: Sequence[str] = ()) -> list[str]:
    """Keep configured order, including missing IDs that must still block partial config."""
    selected = options.get(CONF_EXPOSED_ENTITIES, fallback)
    paused = set(options.get(CONF_PAUSED_ENTITIES, ()))
    return list(dict.fromkeys(eid for eid in selected if eid not in paused))


def save_paused(options: dict[str, Any], paused: set[str]) -> None:
    """Keep only paused IDs still selected and preserve the original empty format."""
    retained = paused.intersection(options.get(CONF_EXPOSED_ENTITIES, ()))
    if retained:
        options[CONF_PAUSED_ENTITIES] = sorted(retained)
    else:
        options.pop(CONF_PAUSED_ENTITIES, None)
