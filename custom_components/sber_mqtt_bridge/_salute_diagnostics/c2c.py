"""C2C status changes and per-feature command confirmations."""

from __future__ import annotations

import time
import uuid
from collections.abc import Callable, Iterable, Set
from dataclasses import asdict, dataclass, field
from typing import Any, Literal

from ._history import Active, Changes, Clock
from ._values import clean_value, public_key, redacted


@dataclass(frozen=True)
class StateDiff:
    """Delta between two consecutive Sber state payloads for one device."""

    ts: float
    entity_id: str
    topic: str
    added: dict[str, Any] = field(default_factory=dict)
    removed: dict[str, Any] = field(default_factory=dict)
    changed: dict[str, dict[str, Any]] = field(default_factory=dict)
    """changed[key] = {"before": value, "after": value}"""
    is_initial: bool = False
    """True when this is the first publish ever seen for the entity —
    every key appears under ``added`` and consumers may choose to hide it."""

    @property
    def is_empty(self) -> bool:
        """True when nothing changed compared to the previous publish."""
        return not self.added and not self.removed and not self.changed

    def as_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable representation."""
        return asdict(self)


class DiffCollector(Changes[StateDiff]):
    def reset_entity(self, entity_id: str) -> None:
        self._reset(entity_id)

    def get_last_state(self, entity_id: str) -> dict[str, Any] | None:
        return self._last_state(entity_id)

    def update(
        self,
        entity_id: str,
        states: Iterable[dict[str, Any]],
        topic: str = "up/status",
    ) -> StateDiff | None:
        values = {s["key"]: clean_value(s.get("value")) for s in states if public_key(s.get("key"))}
        return self._update(entity_id, values, StateDiff, entity_id=entity_id, topic=topic)

    def record_publish_payload(
        self,
        payload: str | dict[str, Any],
        topic: str = "up/status",
    ) -> list[StateDiff]:
        """Parse a full Sber state payload and record a diff per device.

        Convenience entry point for the publish path which already has
        the serialized JSON.  Invalid JSON / unexpected shape returns
        an empty list without raising — DevTools must never affect
        publish success.

        Args:
            payload: JSON string or pre-parsed dict with the Sber
                ``{"devices": {entity_id: {"states": [...]}}}`` shape.
            topic: MQTT topic the payload was sent to.

        Returns:
            The list of non-empty :class:`StateDiff` records produced
            (one per changed device).
        """
        if isinstance(payload, str):
            try:
                import json

                data = json.loads(payload)
            except (ValueError, TypeError):
                return []
        else:
            data = payload

        devices = data.get("devices") if isinstance(data, dict) else None
        if not isinstance(devices, dict):
            return []

        results: list[StateDiff] = []
        for eid, body in devices.items():
            if not isinstance(body, dict):
                continue
            states = body.get("states")
            if not isinstance(states, list):
                continue
            diff = self.update(eid, states, topic=topic)
            if diff is not None:
                results.append(diff)
        return results


ConfirmStatus = Literal["pending", "confirmed", "partial", "not_confirmed", "superseded"]
SubscriberEvent = Literal["command_started", "command_updated", "command_closed"]
ToleranceFn = Callable[[str, str, str], float]

COLOUR_TOLERANCE: dict[str, int] = {"h": 2, "s": 10, "v": 4}
"""Allowed drift per HSV component of a ``light_colour`` value.

Sber saturation (0–1000) comes back through HA's percent scale, so it is
only precise to 10; value (0–1000) comes back through 8-bit brightness,
precise to ~4; hue is degrees on both sides, off by rounding only."""


@dataclass
class KeyCheck:
    """One commanded key and what the bridge reported for it so far."""

    key: str
    sent: dict[str, Any]
    reported: dict[str, Any] | None = None
    matched: bool = False

    def as_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable representation."""
        return asdict(self)


@dataclass
class ConfirmRecord:
    """A Sber command for one entity and the confirmation state of its keys."""

    command_id: str
    entity_id: str
    sent_at: float
    context_id: str | None
    keys: list[KeyCheck] = field(default_factory=list)
    status: ConfirmStatus = "pending"
    closed_at: float | None = None

    def as_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable representation."""
        return {
            "command_id": self.command_id,
            "entity_id": self.entity_id,
            "sent_at": self.sent_at,
            "context_id": self.context_id,
            "keys": [k.as_dict() for k in self.keys],
            "status": self.status,
            "closed_at": self.closed_at,
        }


def _number(raw: Any) -> float | None:
    """Parse an int/float/numeric string, ``None`` for anything else."""
    if isinstance(raw, bool):
        return None
    try:
        return float(raw)
    except (TypeError, ValueError):
        return None


def values_match(sent: dict[str, Any], reported: dict[str, Any], tolerance: float = 0) -> bool:
    """Tell whether a reported Sber value satisfies the commanded one.

    Args:
        sent: The ``value`` object from the command.
        reported: The ``value`` object from the published state.
        tolerance: Allowed absolute difference for INTEGER / FLOAT values.

    Returns:
        True when the types agree and the payloads are equal (within
        tolerance for numbers, per component for colours).
    """
    if redacted(sent) or redacted(reported):
        return False
    kind = sent.get("type")
    if kind != reported.get("type"):
        return False
    if kind in ("INTEGER", "FLOAT"):
        field_name = "integer_value" if kind == "INTEGER" else "float_value"
        a, b = _number(sent.get(field_name)), _number(reported.get(field_name))
        return a is not None and b is not None and abs(a - b) <= tolerance
    if kind == "COLOUR":
        a_col, b_col = sent.get("colour_value"), reported.get("colour_value")
        if not isinstance(a_col, dict) or not isinstance(b_col, dict):
            return False
        for comp, slack in COLOUR_TOLERANCE.items():
            a, b = _number(a_col.get(comp)), _number(b_col.get(comp))
            if a is None or b is None or abs(a - b) > slack:
                return False
        return True
    fields = {"BOOL": "bool_value", "ENUM": "enum_value", "STRING": "string_value"}
    plain_field = fields.get(str(kind))
    if plain_field is None or sent.get(plain_field) is None:
        return False
    return bool(sent[plain_field] == reported.get(plain_field))


def _state_entries(states: Iterable[Any]) -> Iterable[tuple[str, dict[str, Any]]]:
    """Yield ``(key, value)`` for well-formed ``{"key", "value"}`` state entries."""
    for item in states:
        if not isinstance(item, dict):
            continue
        key, value = item.get("key"), item.get("value")
        if public_key(key) and isinstance(key, str) and isinstance(value, dict):
            yield key, clean_value(value)


class CommandConfirmTracker(Active[ConfirmRecord, SubscriberEvent]):
    """Observe C2C commands. The caller supplies command-only features from its catalogue."""

    def __init__(
        self,
        *,
        maxlen: int = 100,
        timeout: float = 10.0,
        tolerance_for: ToleranceFn | None = None,
        command_only: Set[str] = frozenset(),
        clock: Clock = time.time,
    ) -> None:
        super().__init__(maxlen, clock, lambda row: row.command_id)
        self._timeout = timeout
        self._tolerance_for: ToleranceFn = tolerance_for or (lambda *_: 0)
        self._command_only = command_only

    def get(self, command_id: str) -> dict[str, Any] | None:
        return self._lookup(command_id)

    @property
    def timeout(self) -> float:
        """Return seconds a command may stay pending."""
        return self._timeout

    def _close(self, record: ConfirmRecord, status: ConfirmStatus) -> None:
        record.status = status
        record.closed_at = self._clock()
        self._finish(record, "command_closed")

    def record_command(
        self,
        entity_id: str,
        states: Iterable[Any],
        *,
        context_id: str | None = None,
    ) -> ConfirmRecord | None:
        """Start tracking the state-bearing keys of one entity's command.

        Args:
            entity_id: HA entity the command targets.
            states: ``states`` list of the command for this entity.
            context_id: HA context of the command, linking it to its trace.

        Returns:
            The new record, or ``None`` when no key can be confirmed.
        """
        # Zero is the legacy explicit-sweep mode.
        if self._timeout > 0:
            self.sweep()
        checks = [
            KeyCheck(key=feature, sent=value)
            for feature, value in _state_entries(states)
            if feature not in self._command_only
        ]
        if not checks:
            return None
        keys = {c.key for c in checks}
        for older in list(self._active.values()):
            if older.entity_id == entity_id and keys & {c.key for c in older.keys}:
                self._close(older, "superseded")
        record = ConfirmRecord(
            command_id=uuid.uuid4().hex[:12],
            entity_id=entity_id,
            sent_at=self._clock(),
            context_id=context_id,
            keys=checks,
        )
        self._active[record.command_id] = record
        self._notify("command_started", record)
        return record

    def observe_state(self, entity_id: str, states: Iterable[Any]) -> None:
        """Compare a full published state of ``entity_id`` with its pending commands.

        Args:
            entity_id: Entity whose state was published.
            states: ``states`` list of the published snapshot.
        """
        # Zero is the legacy explicit-sweep mode.
        if self._timeout > 0:
            self.sweep()
        pending = [r for r in self._active.values() if r.entity_id == entity_id]
        if not pending:
            return
        reported = dict(_state_entries(states))
        for record in pending:
            changed = False
            for check in record.keys:
                value = reported.get(check.key)
                if value is None or check.matched:
                    continue
                tolerance = self._tolerance_for(entity_id, check.key, str(check.sent.get("type")))
                check.reported = value
                check.matched = values_match(check.sent, value, tolerance)
                changed = True
            if all(c.matched for c in record.keys):
                self._close(record, "confirmed")
            elif changed:
                self._notify("command_updated", record)

    def sweep(self) -> list[str]:
        """Close commands pending longer than the timeout.

        Returns:
            Ids of the commands closed.
        """
        now = self._clock()
        closed: list[str] = []
        for record in list(self._active.values()):
            if now - record.sent_at < self._timeout:
                continue
            partial = any(check.matched for check in record.keys)
            self._close(record, "partial" if partial else "not_confirmed")
            closed.append(record.command_id)
        return closed
