"""Per-user limits on the calls that cost money (each one can fan out to several Bedrock requests).

Sliding windows, kept in memory: the service runs a single task. With more than one,
each task would count separately, so move the counters to DynamoDB before scaling out.
Per-IP flood protection happens earlier, in AWS WAF.
"""

from __future__ import annotations

import threading
import time
from collections import deque
from typing import Callable


class RateLimiter:
    def __init__(self, *windows: tuple[int, float], clock: Callable[[], float] = time.monotonic) -> None:
        """windows: (max calls, seconds) pairs. Every one of them must have room."""
        self._windows = windows
        self._longest = max(seconds for _, seconds in windows)
        self._clock = clock
        self._calls: dict[str, deque[float]] = {}
        self._lock = threading.Lock()

    def check(self, key: str) -> float:
        """Record a call and return 0, or return the seconds to wait (nothing is recorded)."""
        now = self._clock()
        with self._lock:
            calls = self._calls.setdefault(key, deque())
            while calls and now - calls[0] >= self._longest:
                calls.popleft()
            wait = 0.0
            for limit, seconds in self._windows:
                recent = [t for t in calls if now - t < seconds]
                if len(recent) >= limit:
                    wait = max(wait, seconds - (now - recent[-limit]))
            if wait <= 0:
                calls.append(now)
            return wait
