"""In-memory sliding-window rate limiting for the public /token route.

Single process, single replica (matches the SQLite deployment). State resets on restart.
"""
from __future__ import annotations

import threading
import time
from collections import defaultdict, deque
from typing import Callable


class SlidingWindow:
    def __init__(self, limit: int, window_s: float, clock: Callable[[], float] = time.monotonic):
        self.limit, self.window_s, self._clock = limit, window_s, clock
        self._hits: dict[str, deque[float]] = defaultdict(deque)
        self._lock = threading.Lock()

    def _prune(self, q: deque[float], now: float) -> None:
        while q and now - q[0] >= self.window_s:
            q.popleft()

    def check(self, key: str) -> float | None:
        """Record a hit. Returns None if allowed, else seconds until a slot frees up."""
        if self.limit <= 0:
            return None  # disabled
        with self._lock:
            now = self._clock()
            q = self._hits[key]
            self._prune(q, now)
            if len(q) >= self.limit:
                return max(1.0, self.window_s - (now - q[0]))
            q.append(now)
            if len(self._hits) > 10_000:  # bound memory: drop idle keys
                for k in [k for k, v in self._hits.items() if not v or now - v[-1] >= self.window_s]:
                    del self._hits[k]
            return None


def client_ip(forwarded_for: str | None, peer: str | None) -> str:
    """Behind Railway or Caddy the proxy appends the real client address as the LAST entry of
    X-Forwarded-For; earlier entries are client-supplied and spoofable."""
    if forwarded_for:
        last = forwarded_for.split(",")[-1].strip()
        if last:
            return last
    return peer or "unknown"
