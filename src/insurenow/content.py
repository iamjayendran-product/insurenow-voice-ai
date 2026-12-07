"""Call content (transcripts, tool calls, claim values) written off the audio path.

Kept apart from telemetry events on purpose: events are PII-free and drive the KPIs;
this holds what the caller actually said and is only served by /metrics/calls/{id}/content.
Writes go through one background thread so a locked DB never stalls the call. Nothing
here raises, and nothing here logs content.
"""
from __future__ import annotations

import logging
import queue
import threading
from typing import Any

from insurenow.telemetry import Clock, format_ts, utcnow

logger = logging.getLogger(__name__)

_STOP = object()


class ContentRecorder:
    def __init__(self, store: Any, call_id: str, *, enabled: bool = True, clock: Clock = utcnow):
        self._store, self._call_id, self._enabled, self._clock = store, call_id, enabled, clock
        self._closed = False
        self._q: queue.Queue = queue.Queue()
        self._thread: threading.Thread | None = None
        if enabled:
            self._thread = threading.Thread(target=self._run, name="content-writer", daemon=True)
            self._thread.start()

    def message(self, role: str, kind: str, text: str, data: dict | None = None) -> None:
        self._put(("message", role, kind, text, data))

    def field(self, field: str, value: str) -> None:
        self._put(("field", field, value))

    def close(self, timeout: float = 5.0) -> None:
        if self._closed:
            return
        self._closed = True
        if self._thread is not None:
            self._q.put(_STOP)
            self._thread.join(timeout)

    def _put(self, item: tuple) -> None:
        if not self._enabled or self._closed:
            return
        try:
            self._q.put((format_ts(self._clock()), item))
        except Exception as e:  # noqa: BLE001
            logger.warning("content queue failed: %s", type(e).__name__)

    def _run(self) -> None:
        while True:
            entry = self._q.get()
            if entry is _STOP:
                return
            ts, item = entry
            try:
                if item[0] == "message":
                    _, role, kind, text, data = item
                    self._store.add_message(self._call_id, ts, role, kind, text, data)
                else:
                    _, field, value = item
                    self._store.add_field_value(self._call_id, ts, field, value)
            except Exception as e:  # noqa: BLE001
                logger.warning("content write failed: %s", type(e).__name__)
