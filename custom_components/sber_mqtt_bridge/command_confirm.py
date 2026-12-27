"""Supply the C2C catalogue to the independent command observer."""

from salute_c2c_spec._generated import COMMAND_ONLY_FEATURES

from ._salute_diagnostics.c2c import (
    COLOUR_TOLERANCE,
    ConfirmRecord,
    ConfirmStatus,
    KeyCheck,
    SubscriberEvent,
    ToleranceFn,
    values_match,
)
from ._salute_diagnostics.c2c import (
    CommandConfirmTracker as _CommandConfirmTracker,
)

__all__ = [
    "COLOUR_TOLERANCE",
    "CommandConfirmTracker",
    "ConfirmRecord",
    "ConfirmStatus",
    "KeyCheck",
    "SubscriberEvent",
    "ToleranceFn",
    "values_match",
]


class CommandConfirmTracker(_CommandConfirmTracker):
    """Observe only features that can be reported by the connected device."""

    def __init__(self, *, maxlen: int = 100, timeout: float = 10.0, tolerance_for: ToleranceFn | None = None) -> None:
        super().__init__(
            maxlen=maxlen, timeout=timeout, tolerance_for=tolerance_for, command_only=COMMAND_ONLY_FEATURES
        )
