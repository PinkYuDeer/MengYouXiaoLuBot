"""Normalize -> dedup -> publish, with full exception isolation."""

from __future__ import annotations

import collections
import json
import logging
import threading
from typing import Any, Callable, Deque, Dict, List, Optional, Sequence

from .dedup import Deduper
from .schema import Event, default_dedup_key, normalize_event

__all__ = ["Pipeline"]

_LOG = logging.getLogger("receiver.pipeline")


class Pipeline:
    """Turn raw event dicts into published JSON lines.

    ``submit`` normalizes, deduplicates, serializes and hands the line to every
    sink.  No exception raised by a sink (or by a caller-supplied dedup key)
    is ever propagated: failures are counted and exposed through :meth:`stats`.
    """

    def __init__(
        self,
        sinks: Optional[Sequence[Any]] = None,
        deduper: Optional[Deduper] = None,
        dedup_key: Optional[Callable[[Event], str]] = None,
        history: int = 200,
    ) -> None:
        """Create a pipeline.

        :param sinks: objects exposing ``publish(line)``.
        :param deduper: dedup store, defaults to ``Deduper()``.
        :param dedup_key: ``event -> key`` override; defaults to
            :func:`receiver.schema.default_dedup_key`.
        :param history: how many recent events to retain for debugging.
        """
        self.sinks: List[Any] = list(sinks or [])
        self.deduper = deduper if deduper is not None else Deduper()
        self.dedup_key = dedup_key
        self._lock = threading.Lock()
        self._published = 0
        self._duplicates = 0
        self._errors = 0
        self._received = 0
        self._last_errors: Deque[str] = collections.deque(maxlen=20)
        self._events: Deque[Event] = collections.deque(maxlen=max(1, int(history)))

    # -- helpers -----------------------------------------------------------
    def key_for(self, event: Event) -> str:
        """Return the dedup key for a normalized event."""
        if self.dedup_key is not None:
            try:
                return str(self.dedup_key(event))
            except Exception as exc:  # a broken key function must not kill us
                _LOG.warning("dedup_key() failed (%s); using default key", exc)
        return default_dedup_key(event)

    def serialize(self, event: Event) -> str:
        """Serialize a normalized event to one compact JSON line."""
        return json.dumps(event, ensure_ascii=False, separators=(",", ":")) + "\n"

    # -- public API --------------------------------------------------------
    def submit(self, raw: Dict[str, Any]) -> Optional[Event]:
        """Process one raw event.

        :param raw: incoming (un-normalized) event mapping.
        :returns: the normalized event, or ``None`` when it was a duplicate.
        """
        with self._lock:
            self._received += 1
        try:
            event = normalize_event(raw)
        except Exception as exc:  # normalize_event is defensive; belt and braces
            self._record_error("normalize: %s" % exc)
            return None

        try:
            key = self.key_for(event)
        except Exception as exc:  # pragma: no cover - key_for already guards
            self._record_error("dedup key: %s" % exc)
            return None

        if self.deduper.seen(key):
            with self._lock:
                self._duplicates += 1
            return None

        line = self.serialize(event)
        for sink in list(self.sinks):
            try:
                sink.publish(line)
            except Exception as exc:
                self._record_error("%s: %s" % (type(sink).__name__, exc))

        with self._lock:
            self._published += 1
            self._events.append(event)
        return event

    def stats(self) -> Dict[str, int]:
        """Return ``{"published", "duplicates", "errors"}`` counters."""
        with self._lock:
            return {
                "published": self._published,
                "duplicates": self._duplicates,
                "errors": self._errors,
            }

    @property
    def received(self) -> int:
        """Total number of raw events passed to :meth:`submit`."""
        with self._lock:
            return self._received

    def last_events(self, n: int = 10) -> List[Event]:
        """Return up to ``n`` most recently published events (oldest first)."""
        with self._lock:
            events = list(self._events)
        if n is None or n < 0:
            return events
        return events[-n:] if n else []

    def last_errors(self, n: int = 5) -> List[str]:
        """Return up to ``n`` most recent sink/normalization error strings."""
        with self._lock:
            errors = list(self._last_errors)
        if n is None or n < 0:
            return errors
        return errors[-n:] if n else []

    def close(self) -> None:
        """Close every sink that supports it."""
        for sink in list(self.sinks):
            closer = getattr(sink, "close", None) or getattr(sink, "stop", None)
            if callable(closer):
                try:
                    closer()
                except Exception:  # pragma: no cover - defensive
                    pass

    # -- internals ---------------------------------------------------------
    def _record_error(self, message: str) -> None:
        with self._lock:
            self._errors += 1
            self._last_errors.append(message)
