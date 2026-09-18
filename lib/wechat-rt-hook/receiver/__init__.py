"""wechat-rt-hook receiver: realtime message events to published JSON.

Dependency-free (stdlib only) pipeline:

    raw event -> normalize_event() -> Deduper -> sinks (JSONL / UDS / WebSocket)

The Frida bridge lives in :mod:`receiver.frida_source` and is imported
lazily so that the rest of the package works without ``frida`` installed.
"""

from __future__ import annotations

from .dedup import Deduper
from .pipeline import Pipeline
from .schema import Event, normalize_event

__version__ = "0.1.0"

__all__ = ["Event", "Deduper", "normalize_event", "Pipeline", "__version__"]
