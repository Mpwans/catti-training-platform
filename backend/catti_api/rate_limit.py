from __future__ import annotations

from collections import defaultdict, deque
from threading import Lock
import time


class InMemoryRateLimiter:
    """Per-process limiter for local mode; Railway can replace it without API changes."""

    def __init__(self) -> None:
        self._events: dict[str, deque[float]] = defaultdict(deque)
        self._lock = Lock()

    def allow(
        self,
        key: str,
        *,
        limit: int,
        window_seconds: int,
        timestamp: float | None = None,
    ) -> bool:
        current = time.monotonic() if timestamp is None else timestamp
        cutoff = current - window_seconds
        with self._lock:
            events = self._events[key]
            while events and events[0] <= cutoff:
                events.popleft()
            if len(events) >= limit:
                return False
            events.append(current)
            return True
