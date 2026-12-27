"""Bounded histories. Each instance belongs to one source and one config entry."""

from __future__ import annotations

import logging
import time
from collections import deque
from collections.abc import Callable
from copy import deepcopy
from typing import Any, Protocol

_LOGGER = logging.getLogger(__name__)
type Clock = Callable[[], float]
type State = dict[str, Any]


class Row(Protocol):
    def as_dict(self) -> State: ...


class History[T: Row]:
    """Keep ordered completed rows and deliver isolated copies to listeners."""

    def __init__(self, maxlen: int, clock: Clock) -> None:
        self._closed: deque[T] = deque(maxlen=maxlen)
        self._clock = clock
        self._subscribers: set[Callable[..., None]] = set()

    @property
    def maxlen(self) -> int | None:
        return self._closed.maxlen

    def resize(self, new_maxlen: int) -> None:
        self._closed = deque(self._closed, maxlen=new_maxlen)

    def _listen(self, callback: Callable[..., None]) -> Callable[[], None]:
        self._subscribers.add(callback)
        return lambda: self._subscribers.discard(callback)

    def _notify(self, *args: Any) -> None:
        for callback in tuple(self._subscribers):
            try:
                callback(*deepcopy(args))
            except Exception:  # noqa: BLE001 - callbacks are outside the collector
                # A failing observer must not affect delivery or log its exception payload.
                _LOGGER.warning("Diagnostic subscriber failed in %s", type(self).__name__)

    def snapshot(self) -> list[State]:
        return [row.as_dict() for row in self._closed]


class Changes[T: Row](History[T]):
    """Compare successive complete states. A push and a poll share a baseline."""

    def __init__(
        self,
        maxlen: int = 200,
        *,
        include_initial: bool = False,
        clock: Clock = time.time,
    ) -> None:
        super().__init__(maxlen, clock)
        self._last: dict[str, State] = {}
        self._include_initial = include_initial

    def subscribe(self, callback_fn: Callable[[T], None]) -> Callable[[], None]:
        return self._listen(callback_fn)

    def clear(self) -> None:
        self._closed.clear()
        self._last.clear()

    def _reset(self, key: str) -> None:
        self._last.pop(key, None)

    def _last_state(self, key: str) -> State | None:
        return deepcopy(self._last.get(key))

    def _update(
        self,
        key: str,
        values: State,
        build: Callable[..., T],
        **metadata: str,
    ) -> T | None:
        prev = self._last.get(key)
        self._last[key] = deepcopy(values)
        initial = prev is None
        if initial and not self._include_initial:
            return None
        before = prev or {}
        added = {k: v for k, v in values.items() if k not in before}
        removed = {k: v for k, v in before.items() if k not in values}
        changed = {}
        for field, current in values.items():
            if field in before and current != before[field]:
                changed[field] = {"before": before[field], "after": current}
        if not (added or removed or changed):
            return None
        row = build(
            ts=self._clock(),
            added=added,
            removed=removed,
            changed=changed,
            is_initial=initial,
            **metadata,
        )
        self._closed.append(deepcopy(row))
        self._notify(row)
        return row


class Active[T: Row, Event: str](History[T]):
    """Pending operations have no count limit. Only completed ones are evicted."""

    def __init__(self, maxlen: int, clock: Clock, identify: Callable[[T], str]) -> None:
        super().__init__(maxlen, clock)
        self._identify = identify
        self._active: dict[str, T] = {}

    def subscribe(self, callback_fn: Callable[[Event, T], None]) -> Callable[[], None]:
        return self._listen(callback_fn)

    def clear(self) -> None:
        self._active.clear()
        self._closed.clear()

    def snapshot(self, *, include_active: bool = True) -> list[State]:
        result = super().snapshot()
        if include_active:
            result.extend(row.as_dict() for row in self._active.values())
        return result

    def _lookup(self, identifier: str) -> State | None:
        if row := self._active.get(identifier):
            return row.as_dict()
        for completed in reversed(self._closed):
            if self._identify(completed) == identifier:
                return completed.as_dict()
        return None

    def _finish(self, row: T, event: Event) -> None:
        self._active.pop(self._identify(row), None)
        self._closed.append(deepcopy(row))
        self._notify(event, row)
