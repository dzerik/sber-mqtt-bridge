"""Compatibility imports for the diagnostic panel."""

from ._salute_diagnostics.traces import (
    SubscriberEvent,
    Trace,
    TraceCollector,
    TraceEvent,
    TraceEventType,
    TraceStatus,
    TraceTrigger,
)

__all__ = ["SubscriberEvent", "Trace", "TraceCollector", "TraceEvent", "TraceEventType", "TraceStatus", "TraceTrigger"]
