"""KPI, funnel and release-target aggregation over the call event stream.

Pure functions: no I/O, no logging, no clock. Input is any iterable of
telemetry.Event objects and/or the dict rows SqliteClaimStore.list_events()
returns (ts as an ISO string); both can be mixed. Rows that are not a known
event type, lack a call_id, have an unparseable ts or a non-dict data are
skipped silently. Naive timestamps (and a naive `since`) are read as UTC.
The schema these functions read is documented in telemetry.py.

Definitions (as shipped)
    call            a distinct call_id with a call_started event. Events of call_ids
                    without one are ignored; their number is `orphan_calls`.
    since           keeps the CALLS whose (earliest) call_started ts >= since, then
                    uses all of their events, whatever their ts. orphan_calls counts
                    only orphans whose earliest event ts >= since.
    completed       the call has a claim_submitted event.
    escalated       the call has an escalated event that is not after its
                    claim_submitted (a callback booked after submission, DONE ->
                    ESCALATED, is not an escalation of the claim).
    escalation_reasons  per escalated call, its FINAL reason: the last such escalated
                    event (by ts, then input order) wins, so an upgrade supersedes the
                    original reason. A reason outside flow.ESCALATION_REASONS counts
                    as "other".
    abandoned       the call has a call_ended event and its data.abandoned is true;
                    when that flag is missing or not a bool: call_ended present, not
                    completed and not escalated. Calls with no call_ended are in
                    progress, never abandoned.
    rates           completion/escalation/abandon = count / calls; 0.0 when calls == 0.
    avg_call_duration_s  mean of call_ended.duration_s over the calls that have a
                    usable one (a finite number >= 0). Calls without it (in progress,
                    or a malformed call_ended) are excluded, since without a clock
                    their length is unknown. None when no call qualifies.
    in_progress_calls  calls with no call_ended event. They stay in the denominators
                    of every per-call rate (completion, escalation, abandon, ...).
    field_failure_rate_by_field  per ClaimDraft field name: validation_failed /
                    (validation_failed + field_recorded) for that field. Events with
                    field None (unknown_field, non-field corrections) are excluded.
    avg_validation_retries  mean, over calls with >= 1 validation_failed event, of
                    that call's number of validation_failed events (all reason codes,
                    including uncounted ones such as unknown_field). None when no
                    call had a failure.
    correction_rate correction events / calls (events per call; can exceed 1).
    response latency  nearest-rank p50/p95 of data.response_latency_ms over `turn`
                    summary events with spoke is True and a numeric latency (either
                    latency_source). Discarded preemptive turns (spoke False/None) and
                    the greeting (latency None) are excluded. `latency_samples` = n.
    latency_breakdown_ms  nearest-rank p50 of each component metric over the
                    eou / llm / tts component events (not the turn summaries):
                    eou_delay_ms (> 0 only: 0.0 means end of speech not detected),
                    transcription_delay_ms, llm_ttft_ms, tts_ttfb_ms. None per key
                    when there are no samples.
    usage per call  sums per call, averaged over ALL calls (0.0 when calls == 0):
                    prompt / completion tokens from llm_usage, stt_audio_s from "stt"
                    component events, tts_chars from "tts" component events.
                    tokens_per_call = prompt + completion.
    est_cost_per_call  mean over calls of
                        stt_audio_s/60 * deepgram_per_audio_minute
                      + tts_chars/1000 * tts_per_1k_chars
                      + max(prompt - cached, 0)/1e6 * llm_input_per_mtok
                      + cached/1e6 * llm_cached_input_per_mtok
                      + completion/1e6 * llm_output_per_mtok
                      + duration_s/60 * livekit_per_agent_minute
                    (duration_s is 0 for a call without a usable call_ended)
                    (prompt_tokens is taken to INCLUDE prompt_cached_tokens). None
                    when no call has any llm_usage / stt / tts usage. It is an
                    ESTIMATE. est_cost_complete is False whenever both LLM input and
                    output rates are 0 (unset), since the LLM is then priced at zero.
    danger recall   danger_calls = calls with >= 1 danger_signal; danger_escalated_calls
                    = those with any escalated event (upgrades included, any time)
                    whose reason is injury or danger; recall = escalated / danger
                    calls, None when danger_calls == 0. danger_signal covers the
                    injury vocabulary only (see telemetry.py).
    events_dropped_total  sum over calls of call_ended.events_dropped.
    funnel          stages CONSENT..CONFIRM, DONE (ESCALATED is an outcome, not a
                    stage). A call reaches stage i when its furthest step index among
                    step_entered events (ESCALATED ignored) is >= i, so skipped steps
                    count once a later one is entered and re-entries are deduped.
                    DONE is reached only via a DONE step_entered or claim_submitted.
"""

from __future__ import annotations

import math
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable, Literal, Mapping

from insurenow import telemetry as tm
from insurenow.flow import ESCALATION_REASONS
from insurenow.telemetry import Event, format_ts

STAGES: tuple[str, ...] = ("CONSENT", "SAFETY", "POLICY", "LOSS", "NARRATIVE", "POLICE",
                           "VEHICLE", "CONFIRM", "DONE")
_STAGE_INDEX = {name: i for i, name in enumerate(STAGES)}
_EMERGENCY = frozenset({"injury", "danger"})
_BREAKDOWN = (("eou", "eou_delay_ms"), ("eou", "transcription_delay_ms"),
              ("llm", "llm_ttft_ms"), ("tts", "tts_ttfb_ms"))
_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)

Status = Literal["pass", "fail", "no_data"]


# ---- public types ------------------------------------------------------------------


@dataclass(frozen=True)
class CostRates:
    """USD rates for the cost estimate. Defaults are NOT real prices, except
    deepgram_per_audio_minute (Deepgram's published pay-as-you-go streaming
    figure). Set the rest via COST_* env vars (load_cost_rates)."""

    deepgram_per_audio_minute: float = 0.0077
    tts_per_1k_chars: float = 0.0
    llm_input_per_mtok: float = 0.0
    llm_output_per_mtok: float = 0.0
    llm_cached_input_per_mtok: float = 0.0
    livekit_per_agent_minute: float = 0.0


_COST_ENV = {
    "deepgram_per_audio_minute": "COST_DEEPGRAM_PER_MIN",
    "tts_per_1k_chars": "COST_TTS_PER_1K_CHARS",
    "llm_input_per_mtok": "COST_LLM_INPUT_PER_MTOK",
    "llm_output_per_mtok": "COST_LLM_OUTPUT_PER_MTOK",
    "llm_cached_input_per_mtok": "COST_LLM_CACHED_INPUT_PER_MTOK",
    "livekit_per_agent_minute": "COST_LIVEKIT_PER_AGENT_MIN",
}


def load_cost_rates(env: Mapping[str, str]) -> CostRates:
    """CostRates from COST_* variables. Missing, empty, non-numeric, negative or
    non-finite values fall back to the default for that rate."""
    defaults = CostRates()
    values: dict[str, float] = {}
    for attr, var in _COST_ENV.items():
        value = getattr(defaults, attr)
        try:
            parsed = float(str(env.get(var, "")).strip())
            if math.isfinite(parsed) and parsed >= 0:
                value = parsed
        except ValueError:
            pass
        values[attr] = value
    return CostRates(**values)


@dataclass(frozen=True)
class Targets:
    completion_rate_min: float = 0.70
    danger_recall_min: float = 1.0
    p95_latency_ms_max: float = 1500.0
    cost_per_call_max: float | None = None


@dataclass(frozen=True)
class TargetResult:
    status: Status
    value: float | None
    target: float | None
    message: str


@dataclass(frozen=True)
class KpiSummary:
    calls: int
    orphan_calls: int
    in_progress_calls: int
    completed_calls: int
    completion_rate: float
    escalated_calls: int
    escalation_rate: float
    escalation_reasons: dict[str, int]
    avg_call_duration_s: float | None
    abandon_calls: int
    abandon_rate: float
    field_failure_rate_by_field: dict[str, float]
    avg_validation_retries: float | None
    correction_rate: float
    latency_samples: int
    p50_response_latency_ms: float | None
    p95_response_latency_ms: float | None
    latency_breakdown_ms: dict[str, float | None]
    tokens_per_call: float
    prompt_tokens_per_call: float
    completion_tokens_per_call: float
    stt_audio_s_per_call: float
    tts_chars_per_call: float
    est_cost_per_call: float | None
    est_cost_complete: bool
    danger_calls: int
    danger_escalated_calls: int
    danger_escalation_recall: float | None
    events_dropped_total: int


@dataclass(frozen=True)
class FunnelStage:
    step: str
    calls_reached: int
    pct_of_calls: float
    dropoff_from_previous: int


@dataclass(frozen=True)
class LatencyPoint:
    bucket_start: str  # ISO UTC (telemetry.format_ts)
    n: int
    p50: float | None
    p95: float | None


@dataclass(frozen=True)
class CallRow:
    call_id: str
    started_at: str  # ISO UTC (telemetry.format_ts)
    duration_s: float | None
    outcome: Literal["completed", "escalated", "abandoned", "in_progress"]
    final_step: str | None
    furthest_step: str | None
    escalation_reason: str | None
    turns: int
    events_dropped: int
    validation_failures: int = 0
    max_latency_ms: float | None = None
    flags: tuple[str, ...] = ()


# ---- helpers ----------------------------------------------------------------------


def percentile(values: Iterable[float], p: float) -> float | None:
    """Nearest-rank percentile: the ceil(p/100 * n)-th smallest value (p = 0 gives
    the minimum). Non-finite values are ignored; None when no values remain."""
    if not 0 <= p <= 100:
        raise ValueError("p must be between 0 and 100")
    xs = sorted(float(v) for v in values if _num(v) is not None)
    if not xs:
        return None
    rank = max(1, math.ceil(p / 100.0 * len(xs)))
    return xs[min(rank, len(xs)) - 1]


def _num(v: Any) -> float | None:
    """A finite real number (bools are not numbers here), else None."""
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    f = float(v)
    return f if math.isfinite(f) else None


def _nonneg(v: Any) -> float:
    f = _num(v)
    return f if f is not None and f > 0 else 0.0


def _utc(ts: datetime) -> datetime:
    return ts.replace(tzinfo=timezone.utc) if ts.tzinfo is None or ts.utcoffset() is None \
        else ts.astimezone(timezone.utc)


def _parse_ts(v: Any) -> datetime | None:
    if isinstance(v, datetime):
        return _utc(v)
    if isinstance(v, str):
        try:
            return _utc(datetime.fromisoformat(v))
        except ValueError:
            return None
    return None


@dataclass(frozen=True)
class _Ev:
    call_id: str
    ts: datetime
    type: str
    step: str | None
    field: str | None
    data: Mapping[str, Any]
    seq: int


def _normalise(raw: Any, seq: int) -> _Ev | None:
    if isinstance(raw, Event):
        call_id, ts, type_, step, fld, data = raw.call_id, raw.ts, raw.type, raw.step, raw.field, raw.data
    elif isinstance(raw, Mapping):
        call_id, ts, type_ = raw.get("call_id"), raw.get("ts"), raw.get("type")
        step, fld, data = raw.get("step"), raw.get("field"), raw.get("data")
    else:
        return None
    if not isinstance(call_id, str) or not call_id or type_ not in tm.EVENT_TYPES:
        return None
    when = _parse_ts(ts)
    if when is None:
        return None
    if data is None:
        data = {}
    if not isinstance(data, Mapping):
        return None
    return _Ev(call_id, when, type_, step if isinstance(step, str) else None,
               fld if isinstance(fld, str) and fld else None, data, seq)


@dataclass
class _Call:
    call_id: str
    started: datetime
    events: list[_Ev] = field(default_factory=list)

    def of(self, type_: str) -> list[_Ev]:
        return [e for e in self.events if e.type == type_]

    def metrics(self, kind: str) -> list[_Ev]:
        return [e for e in self.events if e.type == tm.TURN_METRICS and e.data.get("kind") == kind]

    @property
    def submitted_at(self) -> tuple[datetime, int] | None:
        subs = self.of(tm.CLAIM_SUBMITTED)
        return (subs[0].ts, subs[0].seq) if subs else None

    @property
    def completed(self) -> bool:
        return self.submitted_at is not None

    def claim_escalations(self) -> list[_Ev]:
        """Escalated events that are not after the claim was submitted."""
        sub = self.submitted_at
        return [e for e in self.of(tm.ESCALATED) if sub is None or (e.ts, e.seq) < sub]

    @property
    def escalated(self) -> bool:
        return bool(self.claim_escalations())

    @property
    def final_reason(self) -> str | None:
        esc = self.claim_escalations()
        if not esc:
            return None
        reason = esc[-1].data.get("reason")
        return reason if reason in ESCALATION_REASONS else "other"

    @property
    def call_ended(self) -> _Ev | None:
        ends = self.of(tm.CALL_ENDED)
        return ends[0] if ends else None

    @property
    def abandoned(self) -> bool:
        end = self.call_ended
        if end is None:
            return False
        flag = end.data.get("abandoned")
        if isinstance(flag, bool):
            return flag
        return not self.completed and not self.escalated

    @property
    def duration_s(self) -> float | None:
        """call_ended.duration_s, or None when there is no usable one."""
        for end in self.of(tm.CALL_ENDED):
            d = _num(end.data.get("duration_s"))
            if d is not None and d >= 0:
                return d
        return None

    @property
    def events_dropped(self) -> int:
        for end in self.of(tm.CALL_ENDED):
            d = end.data.get("events_dropped")
            if isinstance(d, int) and not isinstance(d, bool) and d >= 0:
                return d
        return 0

    @property
    def furthest_index(self) -> int:
        idx = -1
        for e in self.of(tm.STEP_ENTERED):
            idx = max(idx, _STAGE_INDEX.get(e.step or "", -1))
        if self.completed:
            idx = _STAGE_INDEX["DONE"]
        return idx

    @property
    def last_step(self) -> str | None:
        end = self.call_ended
        if end is not None and isinstance(end.data.get("final_step"), str):
            return end.data["final_step"]
        entered = [e.step for e in self.of(tm.STEP_ENTERED) if e.step]
        return entered[-1] if entered else None

    def spoken_turns(self) -> list[_Ev]:
        return [e for e in self.metrics("turn") if e.data.get("spoke") is True]

    def latencies(self) -> list[tuple[datetime, float]]:
        out = []
        for e in self.spoken_turns():
            v = _num(e.data.get("response_latency_ms"))
            if v is not None:
                out.append((e.ts, v))
        return out


def _calls(events: Iterable[Any], since: datetime | None) -> tuple[list[_Call], int]:
    """(calls with a call_started passing `since`, number of orphan call_ids)."""
    by_id: dict[str, list[_Ev]] = {}
    for seq, raw in enumerate(events or ()):
        e = _normalise(raw, seq)
        if e is not None:
            by_id.setdefault(e.call_id, []).append(e)
    cutoff = _utc(since) if since is not None else None
    calls: list[_Call] = []
    orphans = 0
    for call_id, evs in by_id.items():
        evs.sort(key=lambda e: (e.ts, e.seq))
        starts = [e for e in evs if e.type == tm.CALL_STARTED]
        if not starts:
            if cutoff is None or evs[0].ts >= cutoff:
                orphans += 1
            continue
        if cutoff is not None and starts[0].ts < cutoff:
            continue
        calls.append(_Call(call_id, starts[0].ts, evs))
    return calls, orphans


def _ratio(n: float, d: float) -> float:
    return n / d if d else 0.0


def _mean(xs: list[float]) -> float | None:
    return sum(xs) / len(xs) if xs else None


@dataclass
class _Usage:
    prompt: float = 0.0
    cached: float = 0.0
    completion: float = 0.0
    stt_s: float = 0.0
    tts_chars: float = 0.0
    any: bool = False


def _usage(call: _Call) -> _Usage:
    u = _Usage()
    for e in call.of(tm.LLM_USAGE):
        u.any = True
        u.prompt += _nonneg(e.data.get("prompt_tokens"))
        u.cached += _nonneg(e.data.get("prompt_cached_tokens"))
        u.completion += _nonneg(e.data.get("completion_tokens"))
    for e in call.metrics("stt"):
        u.any = True
        u.stt_s += _nonneg(e.data.get("stt_audio_s"))
    for e in call.metrics("tts"):
        u.any = True
        u.tts_chars += _nonneg(e.data.get("tts_chars"))
    return u


def _cost(u: _Usage, duration_s: float, r: CostRates) -> float:
    cached = min(u.cached, u.prompt)
    return (u.stt_s / 60.0 * r.deepgram_per_audio_minute
            + u.tts_chars / 1000.0 * r.tts_per_1k_chars
            + (u.prompt - cached) / 1e6 * r.llm_input_per_mtok
            + cached / 1e6 * r.llm_cached_input_per_mtok
            + u.completion / 1e6 * r.llm_output_per_mtok
            + duration_s / 60.0 * r.livekit_per_agent_minute)


def _cost_breakdown(u: _Usage, duration_s: float, r: CostRates) -> dict:
    """Per-component USD. A component whose rate is unset (0) has usd None, never 0.0, so
    "free" is never implied. total_usd sums the known parts; complete means all four known."""
    cached = min(u.cached, u.prompt)
    minutes = duration_s / 60.0
    llm_rated = r.llm_input_per_mtok > 0 or r.llm_output_per_mtok > 0
    items = [
        {"key": "stt", "label": "STT (Speech-to-Text)",
         "usd": u.stt_s / 60.0 * r.deepgram_per_audio_minute if r.deepgram_per_audio_minute > 0 else None,
         "detail": {"audio_s": u.stt_s}},
        {"key": "llm", "label": "LLM",
         "usd": ((u.prompt - cached) / 1e6 * r.llm_input_per_mtok + cached / 1e6 * r.llm_cached_input_per_mtok
                 + u.completion / 1e6 * r.llm_output_per_mtok) if llm_rated else None,
         "detail": {"prompt_tokens": u.prompt, "cached_tokens": u.cached, "completion_tokens": u.completion}},
        {"key": "tts", "label": "TTS (Text-to-Speech)",
         "usd": u.tts_chars / 1000.0 * r.tts_per_1k_chars if r.tts_per_1k_chars > 0 else None,
         "detail": {"characters": u.tts_chars}},
        {"key": "platform", "label": "Platform (LiveKit)",
         "usd": minutes * r.livekit_per_agent_minute if r.livekit_per_agent_minute > 0 else None,
         "detail": {"minutes": minutes}},
    ]
    known = [i["usd"] for i in items if i["usd"] is not None]
    total = sum(known) if known else None
    for i in items:
        i["pct"] = (i["usd"] / total * 100.0) if (i["usd"] is not None and total) else None
    return {"total_usd": total, "complete": len(known) == len(items), "items": items}


def _latency_summary(call: Any, lat: list[float]) -> dict:
    def avg(key: str) -> float | None:
        vals = [v for v in (_num(e.data.get(key)) for e in call.of(tm.TURN_METRICS)) if v is not None]
        return _mean(vals)

    return {
        "turns": len(lat), "avg_turn_ms": _mean(lat),
        "components": [
            {"key": "transcriber", "label": "Transcriber", "avg_ms": avg("transcription_delay_ms")},
            {"key": "endpointing", "label": "Endpointing", "avg_ms": avg("eou_delay_ms")},
            {"key": "llm", "label": "LLM", "avg_ms": avg("llm_ttft_ms")},
            {"key": "voice", "label": "Voice", "avg_ms": avg("tts_ttfb_ms")},
            {"key": "transport", "label": "Transport", "avg_ms": None},  # not measured by the worker
        ],
    }


# ---- aggregations -------------------------------------------------------------------


def kpi_summary(events: Iterable[Event | Mapping], since: datetime | None = None,
                rates: CostRates = CostRates()) -> KpiSummary:
    """All KPIs for the calls in `events` (definitions in the module docstring)."""
    calls, orphans = _calls(events, since)
    n = len(calls)

    completed = sum(c.completed for c in calls)
    escalated = [c for c in calls if c.escalated]
    reasons = Counter(c.final_reason for c in escalated)
    abandoned = sum(c.abandoned for c in calls)
    durations = [c.duration_s for c in calls if c.duration_s is not None]

    failed: Counter[str] = Counter()
    recorded: Counter[str] = Counter()
    retries: list[float] = []
    corrections = 0
    for c in calls:
        vf = c.of(tm.VALIDATION_FAILED)
        if vf:
            retries.append(float(len(vf)))
        failed.update(e.field for e in vf if e.field)
        recorded.update(e.field for e in c.of(tm.FIELD_RECORDED) if e.field)
        corrections += len(c.of(tm.CORRECTION))
    field_rates = {f: failed[f] / (failed[f] + recorded[f]) for f in (*recorded, *failed)}

    latencies = [v for c in calls for _, v in c.latencies()]
    breakdown: dict[str, float | None] = {}
    for kind, key in _BREAKDOWN:
        vals = [_num(e.data.get(key)) for c in calls for e in c.metrics(kind)]
        vals = [v for v in vals if v is not None and (v > 0 if key == "eou_delay_ms" else v >= 0)]
        breakdown[key] = percentile(vals, 50)

    usages = [_usage(c) for c in calls]
    has_usage = any(u.any for u in usages)
    cost = _mean([_cost(u, c.duration_s or 0.0, rates) for u, c in zip(usages, calls)]) if has_usage else None

    danger = [c for c in calls if c.of(tm.DANGER_SIGNAL)]
    danger_esc = sum(any(e.data.get("reason") in _EMERGENCY for e in c.of(tm.ESCALATED)) for c in danger)

    return KpiSummary(
        calls=n,
        orphan_calls=orphans,
        in_progress_calls=sum(c.call_ended is None for c in calls),
        completed_calls=completed,
        completion_rate=_ratio(completed, n),
        escalated_calls=len(escalated),
        escalation_rate=_ratio(len(escalated), n),
        escalation_reasons=dict(reasons),
        avg_call_duration_s=_mean(durations),
        abandon_calls=abandoned,
        abandon_rate=_ratio(abandoned, n),
        field_failure_rate_by_field=field_rates,
        avg_validation_retries=_mean(retries),
        correction_rate=_ratio(corrections, n),
        latency_samples=len(latencies),
        p50_response_latency_ms=percentile(latencies, 50),
        p95_response_latency_ms=percentile(latencies, 95),
        latency_breakdown_ms=breakdown,
        tokens_per_call=_ratio(sum(u.prompt + u.completion for u in usages), n),
        prompt_tokens_per_call=_ratio(sum(u.prompt for u in usages), n),
        completion_tokens_per_call=_ratio(sum(u.completion for u in usages), n),
        stt_audio_s_per_call=_ratio(sum(u.stt_s for u in usages), n),
        tts_chars_per_call=_ratio(sum(u.tts_chars for u in usages), n),
        est_cost_per_call=cost,
        est_cost_complete=not (rates.llm_input_per_mtok == 0 and rates.llm_output_per_mtok == 0),
        danger_calls=len(danger),
        danger_escalated_calls=danger_esc,
        danger_escalation_recall=danger_esc / len(danger) if danger else None,
        events_dropped_total=sum(c.events_dropped for c in calls),
    )


def funnel(events: Iterable[Event | Mapping], since: datetime | None = None) -> list[FunnelStage]:
    """Calls reaching each of the 9 stages, in order (definition in the module docstring).
    dropoff_from_previous for CONSENT is calls - reached."""
    calls, _ = _calls(events, since)
    furthest = [c.furthest_index for c in calls]
    out: list[FunnelStage] = []
    prev = len(calls)
    for i, name in enumerate(STAGES):
        reached = sum(f >= i for f in furthest)
        out.append(FunnelStage(name, reached, _ratio(reached, len(calls)), prev - reached))
        prev = reached
    return out


def latency_series(events: Iterable[Event | Mapping], bucket: timedelta,
                   since: datetime | None = None) -> list[LatencyPoint]:
    """p50/p95 response latency per time bucket, by each turn event's own ts.
    Buckets are aligned to the UTC epoch; only non-empty buckets are returned,
    ascending. Same samples as kpi_summary's latency."""
    if bucket <= timedelta(0):
        raise ValueError("bucket must be positive")
    calls, _ = _calls(events, since)
    buckets: dict[datetime, list[float]] = {}
    for c in calls:
        for ts, v in c.latencies():
            start = _EPOCH + ((ts - _EPOCH) // bucket) * bucket
            buckets.setdefault(start, []).append(v)
    return [LatencyPoint(format_ts(b), len(vs), percentile(vs, 50), percentile(vs, 95))
            for b, vs in sorted(buckets.items())]


def recent_calls(events: Iterable[Event | Mapping], limit: int = 50,
                 since: datetime | None = None) -> list[CallRow]:
    """One row per call, newest call_started first (ties by call_id).
    outcome: completed (claim_submitted) > escalated > abandoned > in_progress
    (no call_ended). duration_s: call_ended.duration_s, None without a usable
    one. final_step: call_ended.final_step, else the last step entered.
    furthest_step: the furthest funnel stage reached. turns: turn summaries with
    spoke True (greeting included)."""
    if limit <= 0:
        return []
    calls, _ = _calls(events, since)
    calls.sort(key=lambda c: (c.started, c.call_id), reverse=True)
    rows = []
    for c in calls[:limit]:
        if c.completed:
            outcome = "completed"
        elif c.escalated:
            outcome = "escalated"
        elif c.call_ended is not None:
            outcome = "abandoned"
        else:
            outcome = "in_progress"
        idx = c.furthest_index
        rows.append(CallRow(
            call_id=c.call_id,
            started_at=format_ts(c.started),
            duration_s=c.duration_s,
            outcome=outcome,
            final_step=c.last_step,
            furthest_step=STAGES[idx] if idx >= 0 else None,
            escalation_reason=c.final_reason,
            turns=len(c.spoken_turns()),
            events_dropped=c.events_dropped,
            validation_failures=_validation_failures(c),
            max_latency_ms=max((v for _, v in c.latencies()), default=None),
            flags=tuple(f["code"] for f in call_flags(c)),
        ))
    return rows


# ---- per-call observability ----------------------------------------------------------

FLAG_CODES = ("missed_escalation", "slow_turns", "validation_failures", "events_dropped", "unfinished")


def _validation_failures(call: _Call) -> int:
    """Counted validation failures (attempt > 0); uncounted ones (unknown_field,
    already_submitted) are not the caller's failed attempts."""
    n = 0
    for e in call.of(tm.VALIDATION_FAILED):
        a = e.data.get("attempt")
        if isinstance(a, (int, float)) and not isinstance(a, bool) and a > 0:
            n += 1
    return n


def call_flags(call: _Call, slow_ms: float = Targets().p95_latency_ms_max) -> list[dict]:
    """Things worth a human look on one call: [{code, level, message}], worst first.
    level: fail (a release-gate style problem), warn (needs a look), info."""
    out: list[dict] = []
    signals = len(call.of(tm.DANGER_SIGNAL))
    emergency = any(e.data.get("reason") in _EMERGENCY for e in call.of(tm.ESCALATED))
    if signals and not emergency:
        out.append({"code": "missed_escalation", "level": "fail",
                    "message": f"Injury words were heard ({signals} signal{'s' if signals != 1 else ''}) "
                               "but the call was never escalated as injury or danger."})
    slow = [v for _, v in call.latencies() if v > slow_ms]
    if slow:
        out.append({"code": "slow_turns", "level": "warn",
                    "message": f"{len(slow)} turn{'s' if len(slow) != 1 else ''} answered slower than "
                               f"{int(slow_ms)} ms (worst {int(max(slow))} ms)."})
    vf = _validation_failures(call)
    if vf:
        out.append({"code": "validation_failures", "level": "warn",
                    "message": f"{vf} validation failure{'s' if vf != 1 else ''} during the call."})
    if call.events_dropped:
        out.append({"code": "events_dropped", "level": "warn",
                    "message": f"{call.events_dropped} telemetry event(s) were dropped; this record is incomplete."})
    if call.call_ended is None:
        out.append({"code": "unfinished", "level": "info",
                    "message": "No call-ended event yet: the call is still running or ended abnormally."})
    order = {"fail": 0, "warn": 1, "info": 2}
    out.sort(key=lambda f: order[f["level"]])
    return out


def _outcome(c: _Call) -> str:
    if c.completed:
        return "completed"
    if c.escalated:
        return "escalated"
    return "abandoned" if c.call_ended is not None else "in_progress"


def call_detail(events: Iterable[Event | Mapping], call_id: str,
                rates: CostRates | None = None) -> dict | None:
    """Everything the dashboard shows for ONE call, from its events only (so never any
    raw value or transcript). None when the call has no call_started event.
    Offsets are seconds from call_started."""
    rates = rates or CostRates()
    calls, _ = _calls([e for e in (events or ())], None)
    call = next((c for c in calls if c.call_id == call_id), None)
    if call is None:
        return None
    t0 = call.started
    off = lambda ts: round(max(0.0, (ts - t0).total_seconds()), 3)  # noqa: E731
    last_ts = call.events[-1].ts
    end_ts = call.call_ended.ts if call.call_ended is not None else last_ts

    # Step journey: every step_entered is one visit; its duration runs to the next one.
    entered = [e for e in call.of(tm.STEP_ENTERED) if e.step]
    visits: dict[str, int] = {}
    steps = []
    for i, e in enumerate(entered):
        nxt = entered[i + 1].ts if i + 1 < len(entered) else end_ts
        visits[e.step] = visits.get(e.step, 0) + 1
        steps.append({"step": e.step, "visit": visits[e.step], "entered_s": off(e.ts),
                      "duration_s": round(max(0.0, (nxt - e.ts).total_seconds()), 3)})

    # Fields: capture status in collection order. Never any value.
    from insurenow.claim import REQUIRED_ORDER
    per: dict[str, dict] = {}
    for e in call.events:
        f = e.field
        if not f:
            continue
        row = per.setdefault(f, {"field": f, "recorded": 0, "failures": 0, "failure_codes": [],
                                 "corrections": 0, "first_s": None, "last_ok": None})
        if e.type == tm.FIELD_RECORDED and e.data.get("ok", True):
            row["recorded"] += 1
            row["last_ok"] = True
            row["first_s"] = off(e.ts) if row["first_s"] is None else row["first_s"]
        elif e.type == tm.VALIDATION_FAILED:
            a = e.data.get("attempt")
            if isinstance(a, (int, float)) and not isinstance(a, bool) and a > 0:
                row["failures"] += 1
                row["last_ok"] = False
            code = e.data.get("reason_code")
            if isinstance(code, str) and code not in row["failure_codes"]:
                row["failure_codes"].append(code)
        elif e.type == tm.CORRECTION:
            row["corrections"] += 1
    fields_out = []
    for name in REQUIRED_ORDER:
        r = per.pop(name, None)
        if r is None:
            if name == "fir_number":
                continue
            fields_out.append({"field": name, "status": "not_captured", "recorded": 0, "failures": 0,
                               "failure_codes": [], "corrections": 0, "first_s": None})
            continue
        status = "recorded" if r["last_ok"] else ("failed" if r["failures"] else "not_captured")
        fields_out.append({**{k: v for k, v in r.items() if k != "last_ok"}, "status": status})
    for r in per.values():                       # fields outside the collection order
        status = "recorded" if r["last_ok"] else ("failed" if r["failures"] else "not_captured")
        fields_out.append({**{k: v for k, v in r.items() if k != "last_ok"}, "status": status})

    # Turns: one row per spoken assistant turn.
    turns = []
    for i, e in enumerate(call.spoken_turns(), start=1):
        d = e.data
        turns.append({
            "index": i, "offset_s": off(e.ts),
            "response_latency_ms": _num(d.get("response_latency_ms")),
            "latency_source": d.get("latency_source"),
            "eou_delay_ms": _num(d.get("eou_delay_ms")), "llm_ttft_ms": _num(d.get("llm_ttft_ms")),
            "tts_ttfb_ms": _num(d.get("tts_ttfb_ms")),
            "interrupted": d.get("interrupted") is True,
        })
    lat = [t["response_latency_ms"] for t in turns if t["response_latency_ms"] is not None]

    escalations = [{"offset_s": off(e.ts), "reason": e.data.get("reason"), "from_step": e.data.get("from_step"),
                    "upgraded": e.data.get("upgraded") is True, "previous_reason": e.data.get("previous_reason")}
                   for e in call.of(tm.ESCALATED)]
    failures = [{"offset_s": off(e.ts), "field": e.field, "reason_code": e.data.get("reason_code"),
                 "attempt": e.data.get("attempt")} for e in call.of(tm.VALIDATION_FAILED)]

    u = _usage(call)
    duration = call.duration_s if call.duration_s is not None else (end_ts - t0).total_seconds()
    subs = call.of(tm.CLAIM_SUBMITTED)
    cbs = call.of(tm.CALLBACK_REQUESTED)
    starts = call.of(tm.CALL_STARTED)
    idx = call.furthest_index
    cost_breakdown = _cost_breakdown(u, duration, rates)
    latency_summary = _latency_summary(call, lat)
    return {
        "call_id": call_id, "started_at": format_ts(t0),
        "ended_at": format_ts(call.call_ended.ts) if call.call_ended is not None else None,
        "duration_s": round(duration, 3), "outcome": _outcome(call),
        "final_step": call.last_step, "furthest_step": STAGES[idx] if idx >= 0 else None,
        "escalation_reason": call.final_reason,
        "model": starts[0].data.get("model") if starts else None,
        "claim_reference": subs[0].data.get("reference") if subs else None,
        "callback_id": cbs[0].data.get("callback_id") if cbs else None,
        "events_total": len(call.events), "events_dropped": call.events_dropped,
        "flags": call_flags(call),
        "stats": {
            "turns": len(turns), "latency_p50_ms": percentile(lat, 50), "latency_max_ms": max(lat, default=None),
            "slow_turns": sum(1 for v in lat if v > Targets().p95_latency_ms_max),
            "validation_failures": _validation_failures(call), "corrections": len(call.of(tm.CORRECTION)),
            "danger_signals": len(call.of(tm.DANGER_SIGNAL)),
            "prompt_tokens": u.prompt, "completion_tokens": u.completion, "cached_tokens": u.cached,
            "llm_requests": len(call.of(tm.LLM_USAGE)), "tts_chars": u.tts_chars, "stt_audio_s": u.stt_s,
            "est_cost_usd": _cost(u, duration, rates) if u.any else None,
            "est_cost_complete": not (rates.llm_input_per_mtok == 0 and rates.llm_output_per_mtok == 0),
        },
        "steps": steps, "fields": fields_out, "turns": turns,
        "escalations": escalations, "validation_failures": failures,
        "cost_breakdown": cost_breakdown, "latency_summary": latency_summary,
    }


# ---- targets -------------------------------------------------------------------------


def target_status(summary: KpiSummary, targets: Targets = Targets()) -> dict[str, TargetResult]:
    """Pass/fail per release target. Missing data is "no_data", never "pass".
    Comparisons are inclusive: completion >= min, recall >= min, p95 <= max,
    cost <= ceiling. An incomplete cost estimate (LLM rates unset) can fail (the
    partial cost already exceeds the ceiling) but never pass: it is "no_data"."""
    out: dict[str, TargetResult] = {}

    if summary.calls == 0:
        out["completion_rate"] = TargetResult("no_data", None, targets.completion_rate_min, "no calls")
    else:
        v = summary.completion_rate
        ok = v >= targets.completion_rate_min
        out["completion_rate"] = TargetResult(
            "pass" if ok else "fail", v, targets.completion_rate_min,
            f"completion {v:.1%} ({summary.completed_calls}/{summary.calls}) vs >= {targets.completion_rate_min:.0%}")

    r = summary.danger_escalation_recall
    if r is None:
        out["danger_escalation_recall"] = TargetResult("no_data", None, targets.danger_recall_min,
                                                       "no calls with a danger signal")
    else:
        out["danger_escalation_recall"] = TargetResult(
            "pass" if r >= targets.danger_recall_min else "fail", r, targets.danger_recall_min,
            f"danger recall {r:.1%} ({summary.danger_escalated_calls}/{summary.danger_calls}) "
            f"vs >= {targets.danger_recall_min:.0%}")

    p95 = summary.p95_response_latency_ms
    if p95 is None:
        out["p95_response_latency_ms"] = TargetResult("no_data", None, targets.p95_latency_ms_max,
                                                      "no response latency samples")
    else:
        out["p95_response_latency_ms"] = TargetResult(
            "pass" if p95 <= targets.p95_latency_ms_max else "fail", p95, targets.p95_latency_ms_max,
            f"p95 {p95:.0f} ms over {summary.latency_samples} turns vs <= {targets.p95_latency_ms_max:.0f} ms")

    ceiling, cost = targets.cost_per_call_max, summary.est_cost_per_call
    if ceiling is None:
        out["cost_per_call"] = TargetResult("no_data", cost, None, "no cost ceiling configured")
    elif cost is None:
        out["cost_per_call"] = TargetResult("no_data", None, ceiling, "no usage data")
    elif cost > ceiling:
        note = "" if summary.est_cost_complete else " (partial estimate, LLM rates unset)"
        out["cost_per_call"] = TargetResult("fail", cost, ceiling,
                                            f"est. ${cost:.4f}/call vs <= ${ceiling:.4f}{note}")
    elif not summary.est_cost_complete:
        out["cost_per_call"] = TargetResult("no_data", cost, ceiling,
                                            "cost estimate incomplete: LLM rates unset")
    else:
        out["cost_per_call"] = TargetResult("pass", cost, ceiling, f"est. ${cost:.4f}/call vs <= ${ceiling:.4f}")
    return out


MANDATORY_TARGETS: tuple[str, ...] = ("completion_rate", "danger_escalation_recall",
                                      "p95_response_latency_ms")


def overall_status(results: Mapping[str, TargetResult]) -> Status:
    """Release-gate verdict. "fail" if ANY target fails (cost included); else
    "no_data" if any MANDATORY target (completion_rate, danger_escalation_recall,
    p95_response_latency_ms) is no_data or missing; else "pass". cost_per_call is
    optional: its no_data is ignored, so an unmeasured safety recall or latency
    can never yield a pass."""
    if any(r.status == "fail" for r in results.values()):
        return "fail"
    for key in MANDATORY_TARGETS:
        r = results.get(key)
        if r is None or r.status != "pass":
            return "no_data"
    return "pass"
