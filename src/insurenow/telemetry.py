"""Call telemetry: events, sinks, PII masking and LiveKit metrics mapping.

KPIs, evals and the dashboard are computed from these events only, so the
schema below is a contract. Add keys; never rename or repurpose them.

Event
    call_id  every event of one call shares it (``new_call_id()``: "call_" + 12 hex)
    ts       timezone-aware UTC datetime (ISO 8601 with offset when serialized)
    type     one of EVENT_TYPES
    step     ClaimFlow Step *name* ("POLICY", "ESCALATED", ...) when meaningful
    field    a ClaimDraft field name when meaningful
    data     JSON-safe dict, documented per type below. Never raw PII or transcripts.

Types and data (step = the step the call was in when the event happened, i.e.
before the change that caused it; for step_entered, the step just entered)
    call_started        {"model": str | None}
    call_ended          {"duration_s": float, "final_step": str, "completed": bool,
                         "abandoned": bool, "events_dropped": int}
                         completed = a claim was submitted.
                         abandoned = no claim submitted AND never escalated
                         (danger/injury/validation/callback calls are not abandoned).
                         events_dropped = events the SQLite writer dropped on queue
                         overflow before this event (this call's sink).
    step_entered        {}  step = the step just entered. Emitted for the initial
                         CONSENT step by start_call() and then whenever the derived
                         step changes (including ESCALATED and DONE)
    field_recorded      {"ok": true}  field = name. Never the value
    validation_failed   {"reason_code": str, "attempt": int}  field = name. Codes:
                         invalid_format, policy_not_found, policy_expired,
                         vehicle_mismatch, outside_period, future_date, unparseable,
                         blank, unknown_field, already_submitted, invalid
                         attempt = consecutive failures for the field (0 when the
                         failure is not counted: unknown_field, already_submitted).
                         For unknown_field, field is None (the name is free text)
    correction          {"ok": bool}  field = name, or None when the name is not a
                         ClaimDraft field. Follows that field's own field_recorded /
                         validation_failed event
    escalated           {"reason": str, "from_step": str} once when the call first
                         escalates; again with {"upgraded": true,
                         "previous_reason": str} when a higher-priority reason
                         replaces it (validation/other codes -> injury -> danger).
                         from_step = the step at that moment (ESCALATED for upgrades).
                         reason is always in flow.ESCALATION_REASONS: caller_request,
                         distressed, out_of_scope, coverage_question, danger, injury,
                         validation, other. Free text is never kept.
    claim_submitted     {"reference": str, "duration_s": float}
    callback_requested  {"callback_id": str, "reason": str}  reason = the call's
                         effective escalation code (as saved on the callback). The
                         preferred window and phone are never in events.
    danger_signal       {}  a final user transcript used the injury vocabulary of
                         flow.parse_injuries (hurt, injured, bleeding, ambulance,
                         hospital, unconscious, fracture, wound, dead, ...), not
                         negated. No text. It does NOT cover other dangers (fire,
                         theft, threats), so danger recall measured on it is recall
                         on that vocabulary only.
    turn_metrics        data["kind"] says which:
      Component events, one per LiveKit metric object (first-seen and later ones):
        "eou": {"speech_id"?, "eou_delay_ms", "transcription_delay_ms"}
               eou_delay_ms = VAD end of speech -> end-of-turn decision;
               0.0 means "end of speech not detected" (not zero latency).
        "llm": {"speech_id"?, "request_id"?, "llm_ttft_ms"?}  request start -> first
               token; absent if no token. A tool-calling reply has several LLM
               requests under one speech_id.
        "tts": {"speech_id"?, "request_id"?, "tts_ttfb_ms"?, "tts_chars",
                "tts_audio_s", "model"?, "provider"?}
        "stt": {"request_id"?, "stt_audio_s", "model"?, "provider"?}
      Turn summary, at most one per speech_id, emitted when the LiveKit
      SpeechHandle is done (also when interrupted or when components are missing):
        "turn": {"speech_id", "source" ("say" | "generate_reply" | None),
                 "spoke" (an assistant message was played) | None,
                 "interrupted", "eou_delay_ms"?, "llm_ttft_ms"?, "tts_ttfb_ms"?
                 (FIRST value of each for the speech), "response_latency_ms",
                 "latency_source"}
               latency_source "e2e": response_latency_ms = the first assistant
                 ChatMessage.metrics["e2e_latency"] of the speech, i.e. user
                 stopped speaking -> agent audio started playing (livekit 1.8.11
                 agent_activity: started_speaking_at - user stopped_speaking_at).
                 Authoritative; includes tool calls and preemptive generation.
               latency_source "components": e2e unavailable; eou + first llm ttft
                 + first tts ttfb. An approximation: it ignores tool time and
                 playout, and overlaps under preemptive generation.
               latency_source None: response_latency_ms None (no e2e, a component
                 missing, or eou_delay_ms <= 0). source "say" (greeting) has no
                 user turn, so None is expected there.
               For KPIs: component latencies from the eou/llm/tts events, response
               latency from "turn" events with latency_source not None.
    llm_usage           {"model": str | None, "provider"?: str, "prompt_tokens": int,
                         "completion_tokens": int, "prompt_cached_tokens": int,
                         "speech_id"?, "request_id"?}
                         model = metric metadata model_name, else the configured model

Funnel caveats (for KPI code)
    - Steps can be skipped: out-of-order or multi-fact answers fill fields early,
      so a call can go CONSENT, SAFETY, POLICY, NARRATIVE and never enter LOSS.
    - Steps can be re-entered: a correction at CONFIRM can drop back to an
      earlier step and then return to CONFIRM.
    - So a step counts as reached when the call's furthest step index (Step order
      CONSENT..CONFIRM, DONE) is >= that step; dedupe per call_id.
    - Ignore DONE -> ESCALATED (a callback booked after submission).

Milliseconds are rounded to 3 decimals. LiveKit's -1 ("no first token/byte") is
omitted. Stored rows (SqliteClaimStore.list_events) are Event.to_dict() plus an
"id", with data already masked by mask_pii; SqliteEventSink writes from a
background thread, so call flush() before reading.
"""

from __future__ import annotations

import json
import logging
import re
import queue
import secrets
import threading
import time
from dataclasses import dataclass
from dataclasses import field as dc_field
from datetime import datetime, timezone
from typing import Any, Callable, Protocol

from insurenow.pii import mask_pii_fields

CALL_STARTED = "call_started"
CALL_ENDED = "call_ended"
STEP_ENTERED = "step_entered"
FIELD_RECORDED = "field_recorded"
VALIDATION_FAILED = "validation_failed"
CORRECTION = "correction"
ESCALATED = "escalated"
CLAIM_SUBMITTED = "claim_submitted"
CALLBACK_REQUESTED = "callback_requested"
TURN_METRICS = "turn_metrics"
LLM_USAGE = "llm_usage"
DANGER_SIGNAL = "danger_signal"

EVENT_TYPES: frozenset[str] = frozenset({
    CALL_STARTED, CALL_ENDED, STEP_ENTERED, FIELD_RECORDED, VALIDATION_FAILED, CORRECTION,
    ESCALATED, CLAIM_SUBMITTED, CALLBACK_REQUESTED, TURN_METRICS, LLM_USAGE, DANGER_SIGNAL,
})

logger = logging.getLogger("insurenow.telemetry")
event_logger = logging.getLogger("insurenow.events")

Clock = Callable[[], datetime]


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def new_call_id() -> str:
    return "call_" + secrets.token_hex(6)


# ---- event ---------------------------------------------------------------------


@dataclass(frozen=True)
class Event:
    call_id: str
    ts: datetime
    type: str
    step: str | None = None
    field: str | None = None
    data: dict = dc_field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.ts.tzinfo is None or self.ts.utcoffset() is None:
            raise ValueError("Event.ts must be timezone-aware")

    def to_dict(self) -> dict:
        return {
            "call_id": self.call_id,
            "ts": format_ts(self.ts),
            "type": self.type,
            "step": self.step,
            "field": self.field,
            "data": dict(self.data),
        }

    @classmethod
    def from_dict(cls, d: dict) -> Event:
        return cls(
            call_id=d["call_id"],
            ts=datetime.fromisoformat(d["ts"]),
            type=d["type"],
            step=d.get("step"),
            field=d.get("field"),
            data=dict(d.get("data") or {}),
        )


def format_ts(ts: datetime) -> str:
    """Fixed-width UTC ISO string, so stored timestamps compare lexicographically."""
    return ts.astimezone(timezone.utc).isoformat(timespec="microseconds")


# ---- masking -----------------------------------------------------------------------

# Free-text lookalikes, whatever key they sit under: Indian mobile numbers
# (optionally +91 / spaced) and 15-character driving licence numbers.
_PHONE_RE = re.compile(r"(?<![A-Za-z0-9])(?:\+?91[\s-]?)?[6-9]\d{4}[\s-]?\d{5}(?![A-Za-z0-9])")
_LICENCE_RE = re.compile(r"(?<![A-Za-z0-9])[A-Za-z]{2}[\s-]?\d{2}[\s-]?\d{11}(?![A-Za-z0-9])")
REDACTED = "[redacted]"


def _redact(value: Any) -> Any:
    if isinstance(value, str):
        return _LICENCE_RE.sub(REDACTED, _PHONE_RE.sub(REDACTED, value))
    if isinstance(value, dict):
        return {k: _redact(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_redact(v) for v in value]
    return value


def mask_pii(data: dict) -> dict:
    """Defence in depth: events never carry raw PII, but mask known keys and redact
    phone / licence lookalikes anyway. Returns a copy."""
    return _redact(mask_pii_fields(data))


# ---- sinks -------------------------------------------------------------------------


class EventSink(Protocol):
    def emit(self, event: Event) -> None: ...


class NullSink:
    def emit(self, event: Event) -> None:
        return None


class MemorySink:
    """Keeps events in a list (tests)."""

    def __init__(self) -> None:
        self.events: list[Event] = []

    def emit(self, event: Event) -> None:
        self.events.append(event)


_STOP = object()


class SqliteEventSink:
    """Writes masked events to the store's `events` table from one background thread.

    emit() never blocks the caller (the agent's event loop): it masks, then
    put_nowait()s onto a bounded queue. When the queue is full the OLDEST pending
    event is dropped and counted in `dropped`. The writer uses a short SQLite busy
    timeout with a few retries; write failures are swallowed and counted in
    `failed`. Readers (list_events) see only written events: call flush() first.
    """

    def __init__(self, store: Any, *, maxsize: int = 2000, busy_timeout_s: float = 1.0,
                 retries: int = 2, retry_delay_s: float = 0.05, start: bool = True) -> None:
        self._store = store
        self._q: queue.Queue = queue.Queue(maxsize=maxsize)
        self._lock = threading.Lock()
        self._busy_timeout_s = busy_timeout_s
        self._retries = retries
        self._retry_delay_s = retry_delay_s
        self._dropped = 0
        self._failed = 0
        self._closed = False
        self._thread: threading.Thread | None = None
        if start:
            self.start()

    @property
    def dropped(self) -> int:
        return self._dropped

    @property
    def failed(self) -> int:
        return self._failed

    def start(self) -> None:
        with self._lock:
            if self._thread is None and not self._closed:
                self._thread = threading.Thread(target=self._run, name="insurenow-event-writer", daemon=True)
                self._thread.start()

    def emit(self, event: Event) -> None:
        d = event.to_dict()
        d["data"] = mask_pii(d["data"])
        with self._lock:
            if self._closed:
                self._dropped += 1
                return
            while True:
                try:
                    self._q.put_nowait(d)
                    return
                except queue.Full:
                    try:
                        self._q.get_nowait()
                        self._q.task_done()
                        self._dropped += 1
                    except queue.Empty:
                        pass

    def _run(self) -> None:
        while True:
            item = self._q.get()
            try:
                if item is _STOP:
                    return
                self._write(item)
            finally:
                self._q.task_done()

    def _write(self, item: dict) -> None:
        for attempt in range(self._retries + 1):
            try:
                self._store.add_event(item, busy_timeout_s=self._busy_timeout_s)
                return
            except Exception as e:  # noqa: BLE001 - telemetry is best effort
                if attempt == self._retries:
                    self._failed += 1
                    logger.warning("event write failed: %s", type(e).__name__)
                    return
                time.sleep(self._retry_delay_s)

    def flush(self, timeout: float = 5.0) -> bool:
        """Wait until every queued event is written (or dropped). True if drained."""
        if self._thread is None:
            return self._q.unfinished_tasks == 0
        deadline = time.monotonic() + timeout
        with self._q.all_tasks_done:
            while self._q.unfinished_tasks:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                self._q.all_tasks_done.wait(remaining)
        return True

    def close(self, timeout: float = 5.0) -> bool:
        """Drain, then stop the writer. Later emits are dropped (counted)."""
        drained = self.flush(timeout)
        with self._lock:
            if self._closed:
                return drained
            self._closed = True
            thread = self._thread
        if thread is not None:
            try:
                self._q.put(_STOP, timeout=timeout)
            except queue.Full:
                return False
            thread.join(timeout)
        return drained


def emit_json_log(event: Event) -> None:
    """One structured JSON line on `insurenow.events` at INFO, data masked."""
    d = event.to_dict()
    d["data"] = mask_pii(d["data"])
    event_logger.info(json.dumps(d, sort_keys=True, default=str))


class JsonLogSink:
    def emit(self, event: Event) -> None:
        emit_json_log(event)


class CompositeSink:
    """Fans out to every sink; one failing sink never affects the others or the call."""

    def __init__(self, *sinks: EventSink) -> None:
        self._sinks = sinks

    def emit(self, event: Event) -> None:
        for sink in self._sinks:
            safe_emit(sink, event)

    @property
    def dropped(self) -> int:
        return sum(int(getattr(s, "dropped", 0) or 0) for s in self._sinks)

    def flush(self, timeout: float = 5.0) -> bool:
        return all(s.flush(timeout) for s in self._sinks if hasattr(s, "flush"))

    def close(self, timeout: float = 5.0) -> bool:
        return all(s.close(timeout) for s in self._sinks if hasattr(s, "close"))


def safe_emit(sink: EventSink, event: Event) -> None:
    try:
        sink.emit(event)
    except Exception as e:  # noqa: BLE001 - telemetry is best effort
        logger.warning("event sink %s failed: %s", type(sink).__name__, type(e).__name__)


# ---- LiveKit metrics mapping ----------------------------------------------------------


def _ms(seconds: float | None) -> float | None:
    if seconds is None or seconds < 0:  # LiveKit uses -1 for "not available"
        return None
    return round(seconds * 1000.0, 3)


def _ids(metric: Any, *, speech: bool = True, request: bool = True) -> dict:
    out: dict = {}
    if speech and getattr(metric, "speech_id", None):
        out["speech_id"] = metric.speech_id
    if request and getattr(metric, "request_id", None):
        out["request_id"] = metric.request_id
    return out


def _put(d: dict, key: str, value: Any) -> None:
    if value is not None:
        d[key] = value


def _meta(data: dict, metric: Any) -> None:
    meta = getattr(metric, "metadata", None)
    _put(data, "model", getattr(meta, "model_name", None))
    _put(data, "provider", getattr(meta, "model_provider", None))


def events_from_metrics(call_id: str, metric: Any, clock: Clock = utcnow, *,
                        step: str | None = None, model: str | None = None) -> list[Event]:
    """Map one livekit-agents 1.8.11 metric object (EOUMetrics, LLMMetrics,
    TTSMetrics, STTMetrics; matched on its `type`) to events. Others map to []."""
    kind = getattr(metric, "type", None)
    data: dict
    extra: list[Event] = []
    if kind == "eou_metrics":
        data = {"kind": "eou", **_ids(metric, request=False)}
        _put(data, "eou_delay_ms", _ms(metric.end_of_utterance_delay))
        _put(data, "transcription_delay_ms", _ms(metric.transcription_delay))
    elif kind == "llm_metrics":
        data = {"kind": "llm", **_ids(metric)}
        _put(data, "llm_ttft_ms", _ms(metric.ttft))
        usage: dict = {}
        _meta(usage, metric)
        usage.setdefault("model", model)
        usage.update(
            prompt_tokens=metric.prompt_tokens,
            completion_tokens=metric.completion_tokens,
            prompt_cached_tokens=getattr(metric, "prompt_cached_tokens", 0),
            **_ids(metric),
        )
        extra.append(Event(call_id, clock(), LLM_USAGE, step=step, data=usage))
    elif kind == "tts_metrics":
        data = {"kind": "tts", **_ids(metric)}
        _put(data, "tts_ttfb_ms", _ms(metric.ttfb))
        data["tts_chars"] = metric.characters_count
        data["tts_audio_s"] = metric.audio_duration
        _meta(data, metric)
    elif kind == "stt_metrics":
        data = {"kind": "stt", **_ids(metric, speech=False)}
        data["stt_audio_s"] = metric.audio_duration
        _meta(data, metric)
    else:
        return []
    return [Event(call_id, clock(), TURN_METRICS, step=step, data=data), *extra]


_TURN_PARTS = {"eou": "eou_delay_ms", "llm": "llm_ttft_ms", "tts": "tts_ttfb_ms"}
_MAX_PENDING = 64


class MetricsMapper:
    """events_from_metrics, plus one "turn" summary per speech via finish_speech().

    map() remembers the FIRST eou / llm / tts value per speech_id; finish_speech()
    (called when the LiveKit SpeechHandle is done) emits the summary at most once.
    """

    def __init__(self, call_id: str, clock: Clock = utcnow, model: str | None = None) -> None:
        self._call_id = call_id
        self._clock = clock
        self._model = model
        self._pending: dict[str, dict] = {}
        self._done: dict[str, None] = {}  # insertion-ordered set

    def map(self, metric: Any, step: str | None = None) -> list[Event]:
        events = events_from_metrics(self._call_id, metric, self._clock, step=step, model=self._model)
        for ev in events:
            self._collect(ev)
        return events

    def _collect(self, ev: Event) -> None:
        sid, key = ev.data.get("speech_id"), _TURN_PARTS.get(ev.data.get("kind"))
        if ev.type != TURN_METRICS or not sid or key is None or key not in ev.data or sid in self._done:
            return
        self._pending.setdefault(sid, {}).setdefault(key, ev.data[key])
        while len(self._pending) > _MAX_PENDING:
            self._pending.pop(next(iter(self._pending)))

    def finish_speech(self, speech_id: str | None, *, e2e_latency_s: float | None = None,
                      interrupted: bool = False, spoke: bool | None = None,
                      source: str | None = None, step: str | None = None) -> Event | None:
        if not speech_id or speech_id in self._done:
            return None
        self._done[speech_id] = None
        while len(self._done) > _MAX_PENDING:
            self._done.pop(next(iter(self._done)))
        parts = self._pending.pop(speech_id, {})
        latency, latency_source = _ms(e2e_latency_s), "e2e"
        if latency is None:
            latency, latency_source = None, None
            if all(k in parts for k in _TURN_PARTS.values()) and parts["eou_delay_ms"] > 0:
                latency = round(sum(parts[k] for k in _TURN_PARTS.values()), 3)
                latency_source = "components"
        data = {"kind": "turn", "speech_id": speech_id, "source": source, "spoke": spoke,
                "interrupted": bool(interrupted), **parts,
                "response_latency_ms": latency, "latency_source": latency_source}
        return Event(self._call_id, self._clock(), TURN_METRICS, step=step, data=data)
