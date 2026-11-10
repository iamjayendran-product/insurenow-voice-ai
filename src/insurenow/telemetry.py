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
                         "abandoned": bool}   completed = claim submitted;
                         abandoned = no claim submitted and no callback booked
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
    correction          {"ok": bool}  field = name. Follows that field's own
                         field_recorded / validation_failed event
    escalated           {"reason": str, "from_step": str} once when the call first
                         escalates; again with {"upgraded": true,
                         "previous_reason": str} when a higher-priority reason
                         replaces it (validation -> injury -> danger)
    claim_submitted     {"reference": str, "duration_s": float}
    callback_requested  {"callback_id": str, "reason": str}  reason = the call's
                         effective escalation reason (as saved on the callback)
    danger_signal       {}  a final user transcript mentioned injury or danger
                         (negation aware). No text
    turn_metrics        one event per LiveKit metric object, data["kind"] says which:
        "eou": {"speech_id"?, "eou_delay_ms", "transcription_delay_ms"}
        "llm": {"speech_id"?, "request_id"?, "llm_ttft_ms"?}  (absent if no token)
        "tts": {"speech_id"?, "request_id"?, "tts_ttfb_ms"?, "tts_chars", "tts_audio_s"}
        "stt": {"request_id"?, "stt_audio_s"}
        "turn": {"speech_id", "eou_delay_ms", "llm_ttft_ms", "tts_ttfb_ms",
                 "response_latency_ms"}  emitted once per speech_id by MetricsMapper
                 when the first EOU, LLM and TTS metrics of that speech are known;
                 response_latency_ms = eou_delay_ms + llm_ttft_ms + tts_ttfb_ms.
                 It repeats component values: aggregate component latencies from
                 the "eou"/"llm"/"tts" events and response latency from "turn".
    llm_usage           {"model": str | None, "prompt_tokens": int,
                         "completion_tokens": int, "speech_id"?, "request_id"?}
                         model = metric metadata model_name, else the configured model

Milliseconds are rounded to 3 decimals. LiveKit's -1 ("no first token/byte") is
omitted; an EOU delay of 0.0 (end of speech not detected) is kept as 0.0.
Stored rows (SqliteClaimStore.list_events) are Event.to_dict() plus an "id",
with data already masked by mask_pii.
"""

from __future__ import annotations

import json
import logging
import re
import secrets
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


class SqliteEventSink:
    """Writes masked events to the store's `events` table."""

    def __init__(self, store: Any) -> None:
        self._store = store

    def emit(self, event: Event) -> None:
        d = event.to_dict()
        d["data"] = mask_pii(d["data"])
        self._store.add_event(d)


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
        meta = getattr(metric, "metadata", None)
        usage = {
            "model": getattr(meta, "model_name", None) or model,
            "prompt_tokens": metric.prompt_tokens,
            "completion_tokens": metric.completion_tokens,
            **_ids(metric),
        }
        extra.append(Event(call_id, clock(), LLM_USAGE, step=step, data=usage))
    elif kind == "tts_metrics":
        data = {"kind": "tts", **_ids(metric)}
        _put(data, "tts_ttfb_ms", _ms(metric.ttfb))
        data["tts_chars"] = metric.characters_count
        data["tts_audio_s"] = metric.audio_duration
    elif kind == "stt_metrics":
        data = {"kind": "stt", **_ids(metric, speech=False)}
        data["stt_audio_s"] = metric.audio_duration
    else:
        return []
    return [Event(call_id, clock(), TURN_METRICS, step=step, data=data), *extra]


_TURN_PARTS = {"eou": "eou_delay_ms", "llm": "llm_ttft_ms", "tts": "tts_ttfb_ms"}
_MAX_PENDING = 64


class MetricsMapper:
    """events_from_metrics plus one "turn" summary per speech_id carrying
    response_latency_ms once the first EOU, LLM and TTS values of that speech are in."""

    def __init__(self, call_id: str, clock: Clock = utcnow, model: str | None = None) -> None:
        self._call_id = call_id
        self._clock = clock
        self._model = model
        self._pending: dict[str, dict] = {}
        self._done: dict[str, None] = {}  # insertion-ordered set

    def map(self, metric: Any, step: str | None = None) -> list[Event]:
        events = events_from_metrics(self._call_id, metric, self._clock, step=step, model=self._model)
        for ev in list(events):
            summary = self._collect(ev)
            if summary is not None:
                events.append(Event(self._call_id, self._clock(), TURN_METRICS, step=step, data=summary))
        return events

    def _collect(self, ev: Event) -> dict | None:
        if ev.type != TURN_METRICS:
            return None
        sid, key = ev.data.get("speech_id"), _TURN_PARTS.get(ev.data.get("kind"))
        if not sid or key is None or key not in ev.data or sid in self._done:
            return None
        parts = self._pending.setdefault(sid, {})
        parts.setdefault(key, ev.data[key])
        if len(parts) < len(_TURN_PARTS):
            self._trim()
            return None
        del self._pending[sid]
        self._done[sid] = None
        while len(self._done) > _MAX_PENDING:
            self._done.pop(next(iter(self._done)))
        return {
            "kind": "turn",
            "speech_id": sid,
            "eou_delay_ms": parts["eou_delay_ms"],
            "llm_ttft_ms": parts["llm_ttft_ms"],
            "tts_ttfb_ms": parts["tts_ttfb_ms"],
            "response_latency_ms": round(sum(parts[k] for k in _TURN_PARTS.values()), 3),
        }

    def _trim(self) -> None:
        while len(self._pending) > _MAX_PENDING:
            self._pending.pop(next(iter(self._pending)))
