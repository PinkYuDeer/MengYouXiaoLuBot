"""Time-windowed, thread-safe duplicate suppression."""

from __future__ import annotations

import collections
import threading
import time
from typing import Dict

__all__ = ["Deduper"]


class Deduper:
    """Remember recently seen keys and report repeats.

    Keys expire after ``window_seconds`` and the structure never holds more
    than ``max_entries`` keys; the oldest key is evicted first when either
    limit is hit.  All public methods are safe to call from multiple threads.
    """

    def __init__(self, window_seconds: float = 600, max_entries: int = 10000) -> None:
        """Create a deduper.

        :param window_seconds: how long a key stays "seen".
        :param max_entries: hard upper bound on retained keys.
        """
        self.window_seconds = max(0.0, float(window_seconds))
        self.max_entries = max(1, int(max_entries))
        self._lock = threading.Lock()
        self._entries: "collections.OrderedDict[str, float]" = collections.OrderedDict()
        self._total = 0
        self._duplicates = 0

    # -- internals ---------------------------------------------------------
    def _prune(self, now: float) -> None:
        """Drop entries older than the window (caller holds the lock)."""
        if self.window_seconds <= 0:
            return
        while self._entries:
            oldest_key = next(iter(self._entries))
            if now - self._entries[oldest_key] > self.window_seconds:
                del self._entries[oldest_key]
            else:
                break

    # -- public API --------------------------------------------------------
    def seen(self, key: str) -> bool:
        """Register ``key`` and report whether it was already present.

        :param key: dedup key (coerced to ``str``).
        :returns: ``True`` for a duplicate, ``False`` for the first sighting.
        """
        text = "" if key is None else str(key)
        now = time.monotonic()
        with self._lock:
            self._total += 1
            self._prune(now)
            if text in self._entries:
                self._entries[text] = now
                self._entries.move_to_end(text)
                self._duplicates += 1
                return True
            self._entries[text] = now
            self._entries.move_to_end(text)
            while len(self._entries) > self.max_entries:
                self._entries.popitem(last=False)
            return False

    def stats(self) -> Dict[str, int]:
        """Return ``{"total", "duplicates", "unique"}`` counters."""
        with self._lock:
            total = self._total
            duplicates = self._duplicates
            return {
                "total": total,
                "duplicates": duplicates,
                "unique": total - duplicates,
            }

    def clear(self) -> None:
        """Forget all keys and counters."""
        with self._lock:
            self._entries.clear()
            self._total = 0
            self._duplicates = 0

    def __len__(self) -> int:
        """Number of keys currently retained."""
        with self._lock:
            return len(self._entries)
