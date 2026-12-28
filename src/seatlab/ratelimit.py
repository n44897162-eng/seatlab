"""Bounded in-process sliding-window rate limiter."""

from __future__ import annotations

import threading
import time


class RateLimiter:
    """Per-key sliding-window limiter with bounded memory.

    The limiter is process-local; multi-worker deployments should also rely on
    the reverse proxy rate limit. Expired keys are swept periodically and the
    dictionary is capped so client-controlled keys cannot grow memory without
    bound.
    """

    def __init__(
        self,
        *,
        window_seconds: float = 60.0,
        max_keys: int = 4096,
        sweep_interval: float = 60.0,
    ) -> None:
        self.window_seconds = float(window_seconds)
        self.max_keys = int(max_keys)
        self.sweep_interval = float(sweep_interval)
        self._lock = threading.Lock()
        self._buckets: dict[str, list[float]] = {}
        self._last_sweep = 0.0

    def _prune(self, now: float) -> None:
        if (
            now - self._last_sweep < self.sweep_interval
            and len(self._buckets) <= self.max_keys
        ):
            return
        self._last_sweep = now
        stale = [
            key
            for key, bucket in self._buckets.items()
            if not bucket or now - bucket[-1] >= self.window_seconds
        ]
        for key in stale:
            self._buckets.pop(key, None)
        if len(self._buckets) > self.max_keys:
            keep = sorted(
                self._buckets.items(),
                key=lambda item: item[1][-1] if item[1] else 0.0,
                reverse=True,
            )[: self.max_keys]
            self._buckets.clear()
            self._buckets.update(keep)

    def allow(self, key: str, limit: int, *, now: float | None = None) -> bool:
        """Record one hit for ``key``; return False when the limit is exceeded."""
        if limit <= 0:
            return True
        current = time.monotonic() if now is None else float(now)
        with self._lock:
            self._prune(current)
            bucket = [
                stamp
                for stamp in self._buckets.get(key, [])
                if current - stamp < self.window_seconds
            ]
            if len(bucket) >= limit:
                self._buckets[key] = bucket
                return False
            bucket.append(current)
            self._buckets[key] = bucket
            if len(self._buckets) > self.max_keys:
                self._prune(current)
            return True

    def size(self) -> int:
        with self._lock:
            return len(self._buckets)

    def clear(self) -> None:
        with self._lock:
            self._buckets.clear()
            self._last_sweep = 0.0
