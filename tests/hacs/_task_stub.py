"""Task scheduling for unit tests using a MagicMock Home Assistant."""

from collections.abc import Coroutine
from typing import Any
from unittest.mock import MagicMock


def unscheduled_task(coro: Coroutine[Any, Any, Any], **_kwargs: Any) -> MagicMock:
    """Consume the coroutine handed to a mocked scheduler without running HA services.

    Tests of task timing and cancellation install a real event-loop scheduler instead.
    """
    coro.close()
    return MagicMock()
