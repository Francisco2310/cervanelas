"""Thread-safe in-memory sliding-window rate limiter for login and password reset."""

from __future__ import annotations

import threading
import time
from collections import defaultdict, deque


class RateLimiter:
    """Sliding-window attempt limiter keyed by arbitrary string (e.g., IP or email)."""

    def __init__(self, max_attempts: int, window_seconds: int) -> None:
        self.max_attempts = max_attempts
        self.window_seconds = window_seconds
        self._lock = threading.Lock()
        self._events: dict[str, deque[float]] = defaultdict(deque)

    def _prune(self, key: str, now: float) -> deque[float]:
        bucket = self._events[key]
        cutoff = now - self.window_seconds
        while bucket and bucket[0] <= cutoff:
            bucket.popleft()
        return bucket

    def is_limited(self, key: str, now: float | None = None) -> bool:
        """Return True if the key has reached or exceeded max_attempts in the window."""
        ts = time.monotonic() if now is None else now
        with self._lock:
            bucket = self._prune(key, ts)
            return len(bucket) >= self.max_attempts

    def record(self, key: str, now: float | None = None) -> int:
        """Record one attempt/failure for the key and return the current count in window."""
        ts = time.monotonic() if now is None else now
        with self._lock:
            bucket = self._prune(key, ts)
            bucket.append(ts)
            return len(bucket)

    def reset(self, key: str | None = None) -> None:
        """Clear recorded events for one key or all keys (useful on success and tests)."""
        with self._lock:
            if key is None:
                self._events.clear()
            else:
                self._events.pop(key, None)


# Login: max 5 failed attempts in 5 minutes (300s) per IP and per normalized email.
login_rate_limiter = RateLimiter(max_attempts=5, window_seconds=300)

# Password reset: max 3 attempts in 10 minutes (600s) per IP and per normalized email.
password_reset_rate_limiter = RateLimiter(max_attempts=3, window_seconds=600)

# Staff gate PIN: max 5 failed attempts in 5 minutes (300s) per IP/device (RF23).
staff_pin_rate_limiter = RateLimiter(max_attempts=5, window_seconds=300)

# Admin login: max 5 failed attempts in 5 minutes (300s) per IP (RF38).
admin_login_rate_limiter = RateLimiter(max_attempts=5, window_seconds=300)
