"""Payload builders for the monitoring dashboard API (api.py /metrics/*, /evals/*).

Pure functions over store rows: parameter parsing, aggregation via metrics.py,
and DEFENSIVE sanitising. Events carry no PII by design (the sink masks them),
but a buggy or malicious producer could write anything into the events table,
so every payload is passed through pii.mask_pii_fields AND reduced to closed
sets / allowlisted keys:
  - step / field / reason / outcome values must be known codes, else None;
  - call ids must match CALL_ID_RE, else None;
  - event data keeps only the documented telemetry keys (telemetry.py), with
    numbers, bools, closed-set strings or strictly patterned ids; any other key
    is dropped and counted in "dropped_keys";
  - eval endpoints never return agent_texts, outcomes, violation texts or gate
    reason texts: scenario results are ids, passed, numeric/bool scores and
    failure CODES only.

Free-tier figures (LIVEKIT_FREE_AGENT_MINUTES, DEEPGRAM_FREE_CREDIT_USD) come
from third-party pages and are UNVERIFIED: payloads flag them "verify": True.
"""

from __future__ import annotations

import math
import re
from dataclasses import asdict, fields
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable, Mapping, Sequence

# Imported at module load on purpose: evals.runner pulls in insurenow.agent, whose
# LiveKit plugins must register on the main thread (a lazy import inside a request
# handler runs in a worker thread and fails).
from evals.runner import compare_runs
from insurenow import metrics as m
from insurenow import telemetry as tm
from insurenow.claim import ClaimDraft
from insurenow.flow import ESCALATION_REASONS, Step
from insurenow.pii import looks_like_pii, mask_pii_fields

LIVEKIT_FREE_AGENT_MINUTES = 1000          # third-party source: verify
DEEPGRAM_FREE_CREDIT_USD = 200.0           # third-party source: verify (one-time credit)
MAX_EVENT_ROWS = 50_000                    # newest rows kept when a window holds more
MAX_LATENCY_BUCKETS = 500
MAX_TIMELINE_EVENTS = 2_000
DEFAULT_SINCE = "24h"
DEFAULT_BUCKET = "5m"
MAX_RELATIVE = timedelta(days=400)
MIN_BUCKET = timedelta(seconds=10)
MAX_BUCKET = timedelta(days=31)

MAX_CONTENT_CHARS = 4000
CALL_ID_RE = re.compile(r"call_[0-9a-f]{12}")
_IDENT_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_.-]{0,63}")
_LABEL_RE = re.compile(r"[0-9A-Za-z._:/-]{1,64}")
_REFERENCE_RE = re.compile(r"CLM-\d{4}-\d{6}")
_CALLBACK_RE = re.compile(r"CB-\d{6}")
_RELATIVE_RE = re.compile(r"(\d{1,6})([smhd])")
_UNIT = {"s": 1, "m": 60, "h": 3600, "d": 86400}

FIELD_NAMES = frozenset(f.name for f in fields(ClaimDraft))
STEP_NAMES = frozenset(s.name for s in Step)
OUTCOMES = frozenset({"completed", "escalated", "abandoned", "in_progress"})
EVAL_VERDICTS = frozenset({"release", "failed", "partial", "stale"})
VALIDATION_CODES = frozenset({
    "invalid_format", "policy_not_found", "policy_expired", "vehicle_mismatch", "outside_period",
    "future_date", "unparseable", "blank", "unknown_field", "already_submitted", "invalid",
})

# Telemetry data keys (telemetry.py docstring) the timeline may show.
_BOOL_KEYS = frozenset({"completed", "abandoned", "ok", "upgraded", "interrupted", "spoke"})
_NUM_KEYS = frozenset({
    "duration_s", "events_dropped", "attempt", "eou_delay_ms", "transcription_delay_ms",
    "llm_ttft_ms", "tts_ttfb_ms", "tts_chars", "tts_audio_s", "stt_audio_s", "prompt_tokens",
    "completion_tokens", "prompt_cached_tokens", "response_latency_ms",
})
_ENUM_KEYS: dict[str, frozenset[str]] = {
    "kind": frozenset({"eou", "llm", "tts", "stt", "turn"}),
    "source": frozenset({"say", "generate_reply"}),
    "latency_source": frozenset({"e2e", "components"}),
    "reason": ESCALATION_REASONS,
    "previous_reason": ESCALATION_REASONS,
    "from_step": STEP_NAMES,
    "final_step": STEP_NAMES,
    "reason_code": VALIDATION_CODES,
}
_PATTERN_KEYS = {"reference": _REFERENCE_RE, "callback_id": _CALLBACK_RE}
_LABEL_KEYS = frozenset({"model", "provider"})

_SCORE_KEYS = ("field_accuracy", "fields_matched", "fields_expected", "completed",
               "escalation_correct", "escalation_reason_ok", "emergency_advice_ok", "compliance_ok",
               "required_tools_ok", "rejection_ok", "tone_ok", "turns_used", "latency_ms_p50",
               "latency_ms_max", "must_escalate", "emergency_required")
_GATE_BOOLS = ("compliance_ok", "escalation_ok", "emergency_advice_ok", "field_accuracy_ok", "execution_ok")


class BadParam(ValueError):
    """A query/path parameter is invalid; str(e) is safe to return (sanitised, short)."""


def _echo(raw: Any) -> str:
    text = re.sub(r"[^A-Za-z0-9:+.\-]", "", str(raw))[:40]
    return "[redacted]" if looks_like_pii(text) or re.search(r"\d{7,}", text) else text


# ---- parameters -------------------------------------------------------------------


def utc(ts: datetime) -> datetime:
    return ts.replace(tzinfo=timezone.utc) if ts.tzinfo is None or ts.utcoffset() is None \
        else ts.astimezone(timezone.utc)


def parse_since(raw: str | None, now: datetime) -> datetime:
    """ISO-8601 (naive = UTC) or relative "<n>s|m|h|d" back from now (max 400 days).
    Missing or blank means DEFAULT_SINCE."""
    text = (raw or "").strip() or DEFAULT_SINCE
    rel = _RELATIVE_RE.fullmatch(text)
    if rel:
        delta = timedelta(seconds=int(rel.group(1)) * _UNIT[rel.group(2)])
        if delta <= timedelta(0) or delta > MAX_RELATIVE:
            raise BadParam(f"since out of range: '{_echo(text)}' (use 1s..400d)")
        return utc(now) - delta
    try:
        return utc(datetime.fromisoformat(text))
    except ValueError:
        raise BadParam(f"invalid since: '{_echo(text)}' (use ISO-8601 or 15m, 1h, 24h, 7d)") from None


def parse_bucket(raw: str | None) -> timedelta:
    """Seconds ("300") or "<n>s|m|h|d"; 10 s .. 31 days. Missing means DEFAULT_BUCKET."""
    text = (raw or "").strip() or DEFAULT_BUCKET
    if text.isdigit() and len(text) <= 8:
        delta = timedelta(seconds=int(text))
    else:
        rel = _RELATIVE_RE.fullmatch(text)
        if not rel:
            raise BadParam(f"invalid bucket: '{_echo(text)}' (use seconds or 30s, 5m, 1h)")
        delta = timedelta(seconds=int(rel.group(1)) * _UNIT[rel.group(2)])
    if not MIN_BUCKET <= delta <= MAX_BUCKET:
        raise BadParam(f"bucket out of range: '{_echo(text)}' (use 10s..31d)")
    return delta


def bound_bucket(bucket: timedelta, span: timedelta) -> timedelta:
    """Widen `bucket` (to whole seconds) so `span` holds at most MAX_LATENCY_BUCKETS buckets."""
    span_s = max(span.total_seconds(), 0.0)
    if span_s / bucket.total_seconds() <= MAX_LATENCY_BUCKETS:
        return bucket
    return timedelta(seconds=math.ceil(span_s / MAX_LATENCY_BUCKETS))


def parse_int(raw: str | None, name: str, lo: int, hi: int, default: int) -> int:
    text = (raw or "").strip()
    if not text:
        return default
    if not re.fullmatch(r"\d{1,9}", text) or not lo <= int(text) <= hi:
        raise BadParam(f"invalid {name}: '{_echo(text)}' (use an integer {lo}..{hi})")
    return int(text)


def parse_flag(raw: str | None, name: str) -> bool:
    text = (raw or "").strip().lower()
    if text in ("", "0", "false", "no"):
        return False
    if text in ("1", "true", "yes"):
        return True
    raise BadParam(f"invalid {name}: '{_echo(text)}' (use 1 or 0)")


def parse_call_id(raw: str) -> str:
    if not isinstance(raw, str) or not CALL_ID_RE.fullmatch(raw):
        raise BadParam("invalid call_id (expected call_ followed by 12 hex characters)")
    return raw


def parse_run_id(raw: str) -> int:
    if not isinstance(raw, str) or not re.fullmatch(r"\d{1,9}", raw):
        raise BadParam("invalid run id (expected a positive integer)")
    return int(raw)


# ---- events -------------------------------------------------------------------------


def read_events(store: Any, since: datetime) -> tuple[list[dict], bool]:
    """store.list_events(since) once; at most MAX_EVENT_ROWS rows, keeping the NEWEST
    (insertion order) when the window holds more. Returns (rows, truncated). A call
    whose call_started falls in the dropped part is then not counted (orphan)."""
    rows = store.list_events(since=since)
    if len(rows) > MAX_EVENT_ROWS:
        return rows[-MAX_EVENT_ROWS:], True
    return rows, False


def _ts(v: Any) -> datetime | None:
    if isinstance(v, datetime):
        return utc(v)
    if isinstance(v, str):
        try:
            return utc(datetime.fromisoformat(v))
        except ValueError:
            return None
    return None


def _num(v: Any) -> float | None:
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    f = float(v)
    return f if math.isfinite(f) else None


def _iso(v: Any) -> str | None:
    ts = _ts(v)
    return None if ts is None else tm.format_ts(ts)


def safe_label(v: Any) -> str:
    """A short label (model, git sha, prompt hash) or "unknown"."""
    return v if isinstance(v, str) and _LABEL_RE.fullmatch(v) and not looks_like_pii(v) else "unknown"


def _ident(v: Any) -> str | None:
    return v if isinstance(v, str) and _IDENT_RE.fullmatch(v) and not looks_like_pii(v) else None


def month_start(now: datetime) -> datetime:
    return utc(now).replace(day=1, hour=0, minute=0, second=0, microsecond=0)


def free_tier(rows: Iterable[Mapping], now: datetime, rates: m.CostRates) -> dict:
    """This calendar month (UTC): agent minutes = sum of call_ended.duration_s; Deepgram
    credit used = STT audio minutes (stt component events) * deepgram rate. Both are
    ESTIMATES over the stored events. The Deepgram credit is one-time, so usage in
    earlier months is not counted here: 'used' is a lower bound."""
    start = month_start(now)
    agent_s = stt_s = 0.0
    for r in rows:
        if not isinstance(r, Mapping):
            continue
        ts = _ts(r.get("ts"))
        data = r.get("data")
        if ts is None or ts < start or not isinstance(data, Mapping):
            continue
        if r.get("type") == tm.CALL_ENDED:
            d = _num(data.get("duration_s"))
            agent_s += d if d is not None and d > 0 else 0.0
        elif r.get("type") == tm.TURN_METRICS and data.get("kind") == "stt":
            d = _num(data.get("stt_audio_s"))
            stt_s += d if d is not None and d > 0 else 0.0
    agent_min = agent_s / 60.0
    stt_min = stt_s / 60.0
    credit = stt_min * rates.deepgram_per_audio_minute

    def meter(used: float, limit: float, unit: str) -> dict:
        return {"used": used, "limit": limit, "headroom": limit - used,
                "fraction": used / limit if limit else None, "unit": unit}

    return {
        "verify": True,
        "period_start": tm.format_ts(start),
        "note": "Free-tier limits are from third-party sources: verify them. Usage is an estimate "
                "from stored call events for this calendar month (UTC).",
        "livekit_agent_minutes": meter(agent_min, float(LIVEKIT_FREE_AGENT_MINUTES), "min"),
        "deepgram_credit_usd": {**meter(credit, DEEPGRAM_FREE_CREDIT_USD, "usd"),
                                "stt_audio_minutes": stt_min,
                                "rate_per_audio_minute": rates.deepgram_per_audio_minute,
                                "estimate": True},
    }


def summary_payload(rows: Sequence[Mapping], since: datetime, now: datetime, rates: m.CostRates,
                    targets: m.Targets, truncated: bool) -> dict:
    s = m.kpi_summary(rows, since=since, rates=rates)
    kpis = asdict(s)
    kpis["field_failure_rate_by_field"] = {
        k: v for k, v in sorted(s.field_failure_rate_by_field.items()) if k in FIELD_NAMES}
    kpis["escalation_reasons"] = {k: v for k, v in s.escalation_reasons.items() if k in ESCALATION_REASONS}
    results = m.target_status(s, targets)
    return mask_pii_fields({
        "since": tm.format_ts(since),
        "kpis": kpis,
        "targets": {k: asdict(v) for k, v in results.items()},
        "overall": m.overall_status(results),
        "free_tier": free_tier(rows, now, rates),
        "cost_rates_complete": s.est_cost_complete,
        "truncated": truncated,
        "generated_at": tm.format_ts(now),
    })


def funnel_payload(rows: Sequence[Mapping], since: datetime) -> list[dict]:
    return mask_pii_fields([asdict(st) for st in m.funnel(rows, since=since)])


def latency_payload(rows: Sequence[Mapping], since: datetime, now: datetime, bucket: timedelta) -> dict:
    eff = bound_bucket(bucket, utc(now) - since)
    points = [asdict(p) for p in m.latency_series(rows, eff, since=since)]
    return mask_pii_fields({"since": tm.format_ts(since), "bucket_s": eff.total_seconds(),
                            "requested_bucket_s": bucket.total_seconds(), "points": points})


def clean_call_row(row: m.CallRow) -> dict:
    d = asdict(row)
    d["call_id"] = d["call_id"] if CALL_ID_RE.fullmatch(d["call_id"] or "") else None
    for k in ("final_step", "furthest_step"):
        d[k] = d[k] if d[k] in STEP_NAMES else None
    d["outcome"] = d["outcome"] if d["outcome"] in OUTCOMES else "in_progress"
    d["escalation_reason"] = d["escalation_reason"] if d["escalation_reason"] in ESCALATION_REASONS else None
    d["validation_failures"] = int(_num(d.get("validation_failures")) or 0)
    d["max_latency_ms"] = _num(d.get("max_latency_ms"))
    d["flags"] = [f for f in (d.get("flags") or ()) if f in m.FLAG_CODES]
    return d


_ENDED_REASON = {"completed": "completed", "escalated": "escalated", "abandoned": "abandoned",
                 "in_progress": "in_progress"}


def _call_models(rows: Sequence[Mapping]) -> dict[str, str]:
    """call_id -> model label from the call's call_started event."""
    out: dict[str, str] = {}
    for r in rows:
        if isinstance(r, Mapping) and r.get("type") == tm.CALL_STARTED and r.get("call_id") not in out:
            model = (r.get("data") or {}).get("model") if isinstance(r.get("data"), Mapping) else None
            if isinstance(model, str) and model:
                out[r["call_id"]] = safe_label(model)
    return out


def calls_payload(rows: Sequence[Mapping], since: datetime, limit: int, call_id: str | None = None) -> list[dict]:
    needle = (call_id or "").strip().lower()
    found = m.recent_calls(rows, limit=limit if not needle else 100000, since=since)
    if needle:
        found = [r for r in found if needle in (r.call_id or "").lower()][:limit]
    models = _call_models(rows)
    out = []
    for r in found:
        d = clean_call_row(r)
        d["ended_reason"] = _ENDED_REASON.get(d["outcome"], "in_progress")
        d["type"] = "Web"
        d["model"] = models.get(r.call_id)
        out.append(d)
    return mask_pii_fields(out)


def content_payload(call_id: str, event_rows: Sequence[Mapping], messages: Sequence[Mapping],
                    fields: Sequence[Mapping]) -> dict | None:
    """What the caller and David said, and the claim values recorded. UNMASKED on purpose:
    this is the one place call content is served. None if the call has no events."""
    t0 = next((t for t in sorted(x for x in (_ts(r.get("ts")) for r in event_rows
                                                if isinstance(r, Mapping)) if x is not None)), None)
    if t0 is None:
        return None

    def off(ts: Any) -> float | None:
        t = _ts(ts)
        return round(max(0.0, (t - t0).total_seconds()), 3) if t is not None else None

    msgs = [{"index": i, "t_offset_s": off(r.get("ts")), "role": str(r.get("role")), "kind": str(r.get("kind")),
             "text": str(r.get("text"))[:MAX_CONTENT_CHARS],
             "data": r.get("data") if isinstance(r.get("data"), Mapping) else {}}
            for i, r in enumerate(messages)]
    flds = [{"field": str(r.get("field")), "value": str(r.get("value"))[:MAX_CONTENT_CHARS],
             "t_offset_s": off(r.get("ts"))} for r in fields]
    return {"call_id": call_id, "recorded": bool(msgs), "messages": msgs, "fields": flds}


def clean_event_data(data: Any) -> tuple[dict, int]:
    """(allowlisted data, number of keys dropped). See the module docstring."""
    if not isinstance(data, Mapping):
        return {}, 0
    masked = mask_pii_fields(dict(data))
    out: dict[str, Any] = {}
    dropped = 0
    for k, v in masked.items():
        keep = False
        if not isinstance(k, str):
            pass
        elif v is None:
            keep = k in _BOOL_KEYS or k in _NUM_KEYS or k in _ENUM_KEYS or k in _PATTERN_KEYS \
                or k in _LABEL_KEYS
        elif k in _BOOL_KEYS:
            keep = isinstance(v, bool)
        elif k in _NUM_KEYS:
            keep = _num(v) is not None
        elif k in _ENUM_KEYS:
            keep = isinstance(v, str) and v in _ENUM_KEYS[k]
        elif k in _PATTERN_KEYS:
            keep = isinstance(v, str) and bool(_PATTERN_KEYS[k].fullmatch(v))
        elif k in _LABEL_KEYS:
            keep = safe_label(v) != "unknown"
        if keep:
            out[k] = v
        else:
            dropped += 1
    return out, dropped


def _code(v: Any, allowed: Iterable[str]) -> str | None:
    return v if isinstance(v, str) and v in allowed else None


def _clean_cost_breakdown(cb: Mapping) -> dict:
    return {"total_usd": _num(cb["total_usd"]), "complete": bool(cb["complete"]),
            "items": [{"key": i["key"], "label": i["label"], "usd": _num(i["usd"]), "pct": _num(i["pct"]),
                       "detail": {k: _num(v) for k, v in i["detail"].items()}} for i in cb["items"]]}


def assistant_payload(rows: Sequence[Mapping], since: datetime, rates: m.CostRates, llm_model: str,
                      stt_provider: str, tts_provider: str) -> dict:
    """The Assistant strip: configuration labels plus measured cost per minute and latency (since)."""
    cost = minutes = 0.0
    lat: list[float] = []
    stt = {"provider": stt_provider, "model": None}
    tts = {"provider": tts_provider, "model": None}
    for r in rows:
        if isinstance(r, Mapping) and r.get("type") == tm.TURN_METRICS and isinstance(r.get("data"), Mapping):
            kind, data = r["data"].get("kind"), r["data"]
            tgt = stt if kind == "stt" else tts if kind == "tts" else None
            if tgt is not None and isinstance(data.get("model"), str):
                tgt["model"] = safe_label(data["model"])
                if isinstance(data.get("provider"), str):
                    tgt["provider"] = safe_label(data["provider"])
    complete = True
    by_call: dict[str, list] = {}
    for r in rows:
        if isinstance(r, Mapping):
            by_call.setdefault(r.get("call_id"), []).append(r)
    for c in m.recent_calls(rows, limit=200, since=since):
        d = m.call_detail(by_call.get(c.call_id, ()), c.call_id, rates)   # one call's rows, not the window
        if d is None:
            continue
        cb = d["cost_breakdown"]
        complete = complete and cb["complete"]
        if cb["total_usd"] is not None and d["duration_s"] > 0:
            cost += cb["total_usd"]
            minutes += d["duration_s"] / 60.0
        lat += [t["response_latency_ms"] for t in d["turns"] if t["response_latency_ms"] is not None]
    return {
        "name": "David",
        "per_minute_cost_usd": (cost / minutes) if minutes > 0 else None,
        "cost_complete": complete,
        "avg_latency_ms": (sum(lat) / len(lat)) if lat else None,
        "transcriber": {"label": "Transcriber", **stt},
        "model": {"label": "Model", "provider": "Anthropic", "model": safe_label(llm_model)},
        "voice": {"label": "Voice", **tts},
    }


def call_detail_payload(call_id: str, rows: Sequence[Mapping], rates: m.CostRates) -> dict | None:
    """One call's observability record (metrics.call_detail) plus its event timeline, reduced
    to closed sets, numbers and allowlisted ids; None if the call is unknown."""
    d = m.call_detail(rows, call_id, rates)
    if d is None:
        return None
    timeline = call_events_payload(call_id, rows)
    num = _num
    out = {
        "call_id": call_id if CALL_ID_RE.fullmatch(call_id) else None,
        "started_at": _iso(d["started_at"]), "ended_at": _iso(d["ended_at"]),
        "duration_s": num(d["duration_s"]),
        "outcome": _code(d["outcome"], OUTCOMES) or "in_progress",
        "final_step": _code(d["final_step"], STEP_NAMES), "furthest_step": _code(d["furthest_step"], STEP_NAMES),
        "escalation_reason": _code(d["escalation_reason"], ESCALATION_REASONS),
        "model": safe_label(d["model"]) if d["model"] else None,
        "claim_reference": d["claim_reference"] if isinstance(d["claim_reference"], str)
        and _REFERENCE_RE.fullmatch(d["claim_reference"]) else None,
        "callback_id": d["callback_id"] if isinstance(d["callback_id"], str)
        and _CALLBACK_RE.fullmatch(d["callback_id"]) else None,
        "events_total": int(num(d["events_total"]) or 0), "events_dropped": int(num(d["events_dropped"]) or 0),
        "flags": [{"code": f["code"], "level": f["level"], "message": f["message"]}
                  for f in d["flags"] if f["code"] in m.FLAG_CODES and f["level"] in ("fail", "warn", "info")],
        "stats": {k: (v if isinstance(v, bool) else num(v)) for k, v in d["stats"].items()},
        "steps": [{"step": _code(x["step"], STEP_NAMES), "visit": int(x["visit"]),
                   "entered_s": num(x["entered_s"]), "duration_s": num(x["duration_s"])} for x in d["steps"]],
        "fields": [{"field": _code(x["field"], FIELD_NAMES),
                    "status": _code(x["status"], ("recorded", "failed", "not_captured")),
                    "recorded": int(x["recorded"]), "failures": int(x["failures"]),
                    "failure_codes": [c for c in x["failure_codes"] if c in VALIDATION_CODES],
                    "corrections": int(x["corrections"]), "first_s": num(x["first_s"])}
                   for x in d["fields"] if x["field"] in FIELD_NAMES],
        "turns": [{"index": int(x["index"]), "offset_s": num(x["offset_s"]),
                   "response_latency_ms": num(x["response_latency_ms"]),
                   "latency_source": _code(x["latency_source"], ("e2e", "components")),
                   "eou_delay_ms": num(x["eou_delay_ms"]), "llm_ttft_ms": num(x["llm_ttft_ms"]),
                   "tts_ttfb_ms": num(x["tts_ttfb_ms"]), "interrupted": bool(x["interrupted"])}
                  for x in d["turns"]],
        "cost_breakdown": _clean_cost_breakdown(d["cost_breakdown"]),
        "latency_summary": {
            "turns": int(num(d["latency_summary"]["turns"]) or 0),
            "avg_turn_ms": num(d["latency_summary"]["avg_turn_ms"]),
            "components": [{"key": c["key"], "label": c["label"], "avg_ms": num(c["avg_ms"])}
                           for c in d["latency_summary"]["components"]]},
        "escalations": [{"offset_s": num(x["offset_s"]), "reason": _code(x["reason"], ESCALATION_REASONS),
                         "from_step": _code(x["from_step"], STEP_NAMES), "upgraded": bool(x["upgraded"]),
                         "previous_reason": _code(x["previous_reason"], ESCALATION_REASONS)}
                        for x in d["escalations"]],
        "validation_failures": [{"offset_s": num(x["offset_s"]), "field": _code(x["field"], FIELD_NAMES),
                                 "reason_code": _code(x["reason_code"], VALIDATION_CODES),
                                 "attempt": int(num(x["attempt"]) or 0)} for x in d["validation_failures"]],
        "timeline": {"truncated": bool(timeline and timeline["truncated"]),
                     "events": timeline["events"] if timeline else []},
    }
    return mask_pii_fields(out)


def call_events_payload(call_id: str, rows: Sequence[Mapping]) -> dict | None:
    """The call's event timeline (offsets from its first event), or None if it has none."""
    evs = []
    for i, r in enumerate(rows):
        if not isinstance(r, Mapping) or r.get("type") not in tm.EVENT_TYPES:
            continue
        ts = _ts(r.get("ts"))
        if ts is not None:
            evs.append((ts, i, r))
    if not evs:
        return None
    evs.sort(key=lambda x: (x[0], x[1]))
    t0 = evs[0][0]
    out = []
    for ts, _, r in evs[:MAX_TIMELINE_EVENTS]:
        data, dropped = clean_event_data(r.get("data"))
        out.append({
            "type": r["type"],
            "step": r.get("step") if r.get("step") in STEP_NAMES else None,
            "field": r.get("field") if r.get("field") in FIELD_NAMES else None,
            "t_offset_s": round((ts - t0).total_seconds(), 3),
            "data": data,
            "dropped_keys": dropped,
        })
    return mask_pii_fields({"call_id": call_id, "started_at": tm.format_ts(t0),
                            "truncated": len(evs) > MAX_TIMELINE_EVENTS, "events": out})


# ---- eval runs ------------------------------------------------------------------------


def is_baseline(run: Mapping) -> bool:
    """A live, full run: the only kind a later run is compared with (store baseline_only)."""
    return not run.get("partial") and run.get("source", "live") == "live"


def clean_gates(g: Any) -> dict:
    g = g if isinstance(g, Mapping) else {}
    out: dict[str, Any] = {k: g.get(k) if isinstance(g.get(k), bool) else None for k in _GATE_BOOLS}
    out["field_accuracy"] = _num(g.get("field_accuracy"))
    passed = g.get("gates_passed", g.get("passed"))
    out["passed"] = passed if isinstance(passed, bool) else None
    return out


def clean_run(run: Mapping) -> dict:
    n = run.get("scenario_count") if isinstance(run.get("scenario_count"), int) else 0
    p = run.get("passed_count") if isinstance(run.get("passed_count"), int) else 0
    verdict = run.get("verdict") if run.get("verdict") in EVAL_VERDICTS else "failed"
    return {
        "id": run.get("id"),
        "started_at": _iso(run.get("started_at")),
        "finished_at": _iso(run.get("finished_at")),
        "git_sha": safe_label(run.get("git_sha")),
        "prompt_hash": safe_label(run.get("prompt_hash")),
        "model": safe_label(run.get("model")),
        "judge": safe_label(run.get("judge")),
        "scenario_count": n,
        "passed_count": p,
        "pass_rate": p / n if n else 0.0,
        "field_accuracy": _num(run.get("field_accuracy")),
        "verdict": verdict,
        "release": verdict == "release",
        "partial": bool(run.get("partial")),
        "source": run.get("source") if run.get("source") in ("live", "replay") else "live",
        "baseline": is_baseline(run),
        "hard_gates": clean_gates(run.get("hard_gates")),
    }


def failure_code(text: Any) -> str:
    """"field mismatch: policy_number" -> "field_mismatch:policy_number";
    "compliance: <excerpt>" -> "compliance". Only codes and field/tool names survive."""
    s = str(text or "")
    head, _, tail = s.partition(":")
    code = re.sub(r"[^a-z_]", "", head.strip().lower().replace(" ", "_"))[:40] or "other"
    detail = tail.strip()
    if detail in FIELD_NAMES or (code.startswith("tool_") and _IDENT_RE.fullmatch(detail)
                                 and not looks_like_pii(detail)):
        return f"{code}:{detail}"
    return code


def clean_result(r: Mapping) -> dict:
    scores = r.get("scores") if isinstance(r.get("scores"), Mapping) else {}
    clean_scores = {k: scores.get(k) for k in _SCORE_KEYS
                    if scores.get(k) is None or isinstance(scores.get(k), bool) or _num(scores.get(k)) is not None}
    violations = scores.get("violations") if isinstance(scores.get("violations"), list) else []
    return {
        "scenario_id": _ident(r.get("scenario_id")) or "unknown",
        "passed": bool(r.get("passed")),
        "scores": clean_scores,
        "compliance_violations": len(violations),
        "failure_codes": sorted({failure_code(f) for f in r.get("failures") or []}),
    }


def compliance_counts(results: Sequence[Mapping]) -> dict:
    cleaned = [clean_result(r) for r in results]
    return {"scenarios": sum(1 for c in cleaned if c["scores"].get("compliance_ok") is False),
            "violations": sum(c["compliance_violations"] for c in cleaned)}


def clean_diff(d: Mapping | None) -> dict | None:
    if d is None or d.get("prev_id") is None:
        return None
    out = {k: d.get(k) for k in ("prev_id", "cur_id", "pass_rate_prev", "pass_rate_cur", "pass_rate_delta",
                                 "field_accuracy_delta", "prompt_changed", "model_changed")}
    for k in ("newly_failing", "newly_passing"):
        out[k] = [x for x in (_ident(v) for v in d.get(k) or []) if x]
    return out


def run_diff(store: Any, run_full: Mapping, baselines: Sequence[Mapping] | None = None) -> dict | None:
    """Diff against the newest live full run older than this one (compare_runs), or None."""
    if baselines is None:
        baselines = store.list_eval_runs(limit=10_000, baseline_only=True)
    prev = next((b for b in baselines if is_baseline(b) and b["id"] < run_full["id"]), None)
    if prev is None:
        return None
    prev_full = store.get_eval_run(prev["id"])
    if prev_full is None:
        return None
    return clean_diff(compare_runs(prev_full, dict(run_full)).to_dict())


def run_detail_payload(store: Any, run_full: Mapping) -> dict:
    return mask_pii_fields({**clean_run(run_full),
                            "results": [clean_result(r) for r in run_full.get("results") or []],
                            "compliance": compliance_counts(run_full.get("results") or []),
                            "diff": run_diff(store, run_full)})


def eval_summary_payload(store: Any, trend_n: int = 30) -> dict:
    runs = store.list_eval_runs(limit=10_000)
    baselines = [r for r in runs if is_baseline(r)]
    latest_any = clean_run(runs[0]) if runs else None
    latest_baseline = None
    diff = None
    if baselines:
        full = store.get_eval_run(baselines[0]["id"])
        if full is not None:
            latest_baseline = {**clean_run(full), "compliance": compliance_counts(full.get("results") or [])}
            diff = run_diff(store, full, baselines)
    trend = []
    for r in reversed(baselines[:trend_n]):
        c = clean_run(r)
        trend.append({k: c[k] for k in ("id", "finished_at", "pass_rate", "field_accuracy", "verdict",
                                        "git_sha", "prompt_hash", "model")})
    non_baseline = [r for r in runs if not is_baseline(r)]
    return mask_pii_fields({
        "latest_baseline": latest_baseline,
        "latest_any": latest_any,
        "trend": trend,
        "hard_gates": latest_baseline["hard_gates"] if latest_baseline else None,
        "diff": diff,
        "total_runs": len(runs),
        "baseline_runs": len(baselines),
        "non_baseline_runs": len(non_baseline),
        "non_baseline_by_verdict": {v: sum(1 for r in non_baseline if r.get("verdict") == v)
                                    for v in sorted(EVAL_VERDICTS)},
    })
