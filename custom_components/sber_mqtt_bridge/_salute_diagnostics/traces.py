"""Correlation of commands, service calls and state updates by context ID."""

from __future__ import annotations

import time
import uuid
from collections.abc import Iterable
from dataclasses import asdict, dataclass, field
from typing import Any, Literal

from ._history import Active, Clock
from ._payload import trace_payload

TraceTrigger = Literal["sber_command", "ha_state_change", "unknown"]
TraceStatus = Literal["active", "success", "failed", "timeout"]
TraceEventType = Literal[
    "sber_command",
    "ha_service_call",
    "ha_state_changed",
    "publish_out",
    "silent_rejection",
]
SubscriberEvent = Literal["trace_started", "trace_updated", "trace_closed"]


@dataclass
class TraceEvent:
    """A single event within a correlation trace."""

    ts: float
    type: TraceEventType
    entity_id: str | None = None
    topic: str | None = None
    payload: Any = None
    duration_ms: float | None = None

    def as_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable representation."""
        return asdict(self)


@dataclass
class Trace:
    """A correlation trace — one logical transaction spanning Sber ↔ HA."""

    trace_id: str
    started_at: float
    trigger: TraceTrigger
    entity_ids: set[str] = field(default_factory=set)
    events: list[TraceEvent] = field(default_factory=list)
    status: TraceStatus = "active"
    last_event_at: float = 0.0
    closed_at: float | None = None

    def as_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable representation (``entity_ids`` as list)."""
        return {
            "trace_id": self.trace_id,
            "started_at": self.started_at,
            "trigger": self.trigger,
            "entity_ids": sorted(self.entity_ids),
            "events": [e.as_dict() for e in self.events],
            "status": self.status,
            "last_event_at": self.last_event_at,
            "closed_at": self.closed_at,
        }


class TraceCollector(Active[Trace, SubscriberEvent]):
    """A correlation trace records transport progress, not device confirmation."""

    def __init__(
        self,
        maxlen: int = 100,
        trace_timeout: float = 10.0,
        *,
        clock: Clock = time.time,
    ) -> None:
        super().__init__(maxlen, clock, lambda row: row.trace_id)
        self._trace_timeout = trace_timeout
        self._last_trace_per_entity: dict[str, str] = {}

    def get(self, trace_id: str) -> dict[str, Any] | None:
        return self._lookup(trace_id)

    def clear(self) -> None:
        super().clear()
        self._last_trace_per_entity.clear()

    @property
    def trace_timeout(self) -> float:
        """Return the configured inactivity timeout in seconds."""
        return self._trace_timeout

    def set_trace_timeout(self, seconds: float) -> None:
        """Update the inactivity timeout."""
        self._trace_timeout = seconds

    def begin(
        self,
        *,
        trace_id: str | None,
        trigger: TraceTrigger,
        entity_ids: Iterable[str],
        topic: str | None = None,
        payload: Any = None,
    ) -> Trace:
        """Open a new trace (or reuse an existing active trace with the same id).

        Args:
            trace_id: Correlation id — typically ``event.context.id``. ``None``
                or empty string triggers a synthetic uuid so ad-hoc calls still
                produce a valid trace.
            trigger: What caused this trace (``sber_command`` /
                ``ha_state_change``).
            entity_ids: Entities involved; more may be added via subsequent
                :meth:`record` calls.
            topic: MQTT topic for the initiating event (if any).
            payload: Initiating payload (stored as-is in the first event).

        Returns:
            The active :class:`Trace` (new or existing).
        """
        tid = trace_id or f"synthetic-{uuid.uuid4().hex[:12]}"
        now = self._clock()
        ids = set(entity_ids)

        existing = self._active.get(tid)
        if existing is not None:
            existing.entity_ids.update(ids)
            existing.last_event_at = now
            for eid in ids:
                self._last_trace_per_entity[eid] = tid
            return existing

        trace = Trace(
            trace_id=tid,
            started_at=now,
            trigger=trigger,
            entity_ids=ids,
            last_event_at=now,
        )
        event = TraceEvent(
            ts=now,
            type="sber_command" if trigger == "sber_command" else "ha_state_changed",
            entity_id=next(iter(ids)) if len(ids) == 1 else None,
            topic=topic,
            payload=trace_payload(payload),
        )
        trace.events.append(event)
        self._active[tid] = trace
        for eid in ids:
            self._last_trace_per_entity[eid] = tid
        self._notify("trace_started", trace)
        return trace

    def record(
        self,
        trace_id: str | None,
        *,
        type_: TraceEventType,
        entity_id: str | None = None,
        topic: str | None = None,
        payload: Any = None,
        duration_ms: float | None = None,
        trigger_if_new: TraceTrigger = "unknown",
    ) -> Trace | None:
        """Append an event to the trace identified by ``trace_id``.

        If the trace does not exist yet, a new one is opened with
        ``trigger_if_new`` — this covers HA state changes that weren't
        pre-registered by :meth:`begin`.

        Return ``None`` if the id is empty or a subscriber closed or replaced
        the new trace before the event could be recorded.
        """
        if not trace_id:
            return None
        trace = self._active.get(trace_id)
        if trace is None:
            trace = self.begin(
                trace_id=trace_id,
                trigger=trigger_if_new,
                entity_ids=[entity_id] if entity_id else [],
                topic=topic,
                payload=None,  # avoid duplicating payload in both begin-event and recorded event
            )
            # begin() synchronously notifies subscribers, which can close the trace.
            if self._active.get(trace_id) is not trace:
                return None

        now = self._clock()
        event = TraceEvent(
            ts=now,
            type=type_,
            entity_id=entity_id,
            topic=topic,
            payload=trace_payload(payload),
            duration_ms=duration_ms,
        )
        trace.events.append(event)
        trace.last_event_at = now
        if entity_id:
            trace.entity_ids.add(entity_id)
            self._last_trace_per_entity[entity_id] = trace.trace_id
        self._notify("trace_updated", trace)
        return trace

    def _latest(self, entity_id: str) -> Trace | None:
        """Resolve the current trace for a report without its context id."""
        tid = self._last_trace_per_entity.get(entity_id)
        return self._active.get(tid) if tid is not None else None

    def record_publish(self, entity_id: str, topic: str, payload: Any = None) -> Trace | None:
        """Attach an outbound publish to the most recent trace for ``entity_id``.

        Outbound publishes lose the original HA Context (they're typically
        fired from a debounced/batched path), so we fall back to the
        per-entity last-known trace_id.  Returns ``None`` if no trace is
        currently active for this entity.

        A trace idle beyond ``trace_timeout`` is closed here instead of
        extended: its chain has finished, and the publish belongs to
        something later (e.g. a full-state republish) even though it names
        the same entity.  Otherwise a trace the periodic sweep has not
        reached yet would absorb it.
        """
        trace = self._latest(entity_id)
        if trace is None:
            return None
        now = self._clock()
        if now - trace.last_event_at >= self._trace_timeout:
            self.close(trace.trace_id)
            return None
        event = TraceEvent(
            ts=now,
            type="publish_out",
            entity_id=entity_id,
            topic=topic,
            payload=trace_payload(payload),
        )
        trace.events.append(event)
        trace.last_event_at = now
        self._notify("trace_updated", trace)
        return trace

    def record_silent_rejection(self, entity_ids: Iterable[str]) -> list[str]:
        """Mark active traces for the given entities as failed due to silent rejection.

        Returns the list of trace_ids affected.
        """
        affected: list[str] = []
        now = self._clock()
        for eid in entity_ids:
            trace = self._latest(eid)
            if trace is None:
                continue
            trace.events.append(
                TraceEvent(
                    ts=now,
                    type="silent_rejection",
                    entity_id=eid,
                )
            )
            trace.last_event_at = now
            trace.status = "failed"
            self._notify("trace_updated", trace)
            affected.append(trace.trace_id)
        return affected

    def close(self, trace_id: str, *, status: TraceStatus | None = None) -> Trace | None:
        """Close an active trace and move it to the closed ring buffer.

        If ``status`` is omitted, pick ``success`` (any ha_service_call or
        publish_out seen) otherwise ``timeout``.  Already-``failed`` traces
        keep their status.
        """
        trace = self._active.pop(trace_id, None)
        if trace is None:
            return None
        if status is not None:
            trace.status = status
        elif trace.status == "active":
            progress = {"ha_service_call", "publish_out", "ha_state_changed"}
            has_progress = any(event.type in progress for event in trace.events)
            trace.status = "success" if has_progress else "timeout"
        trace.closed_at = self._clock()
        # Forget per-entity pointer only if it still points at this trace.
        for eid in list(self._last_trace_per_entity):
            if self._last_trace_per_entity[eid] == trace_id:
                del self._last_trace_per_entity[eid]
        self._finish(trace, "trace_closed")
        return trace

    def sweep(self) -> list[str]:
        """Close any active traces that have been idle beyond the timeout.

        Intended to be called from an existing periodic tick (e.g. the
        bridge's housekeeping loop). Returns closed trace_ids.
        """
        now = self._clock()
        to_close = []
        for trace_id, trace in self._active.items():
            if now - trace.last_event_at >= self._trace_timeout:
                to_close.append(trace_id)
        for tid in to_close:
            self.close(tid)
        return to_close
