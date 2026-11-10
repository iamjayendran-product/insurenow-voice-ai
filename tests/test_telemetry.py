"""Telemetry: event model, sinks, PII masking, ClaimFlow events and metrics mapping."""

import json
import logging
import threading
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from insurenow import telemetry as t
from insurenow.flow import ClaimFlow, Step, mentions_danger
from insurenow.store import SqliteClaimStore, seed_policies
from insurenow.telemetry import (
    EVENT_TYPES,
    CompositeSink,
    Event,
    MemorySink,
    MetricsMapper,
    NullSink,
    SqliteEventSink,
    emit_json_log,
    events_from_metrics,
    mask_pii,
    new_call_id,
)

TODAY = date(2026, 11, 5)
T0 = datetime(2026, 11, 5, 10, 0, 0, tzinfo=timezone.utc)

VALID = {
    "injuries": "no",
    "policy_number": "IN-AUTO-1001",
    "vehicle_registration": "MH12AB1234",
    "caller_name": "Rajesh Kumar",
    "caller_phone": "9876543210",
    "loss_type": "own damage",
    "loss_date": "2026-10-31",
    "loss_time": "around 6 pm",
    "loss_place": "FC Road, Pune",
    "narrative": "A bike hit my rear bumper at a signal.",
    "driver_name": "Rajesh Kumar",
    "driver_licence": "MH1220110012345",
    "driver_is_insured": "yes",
    "police_informed": "no",
    "drivable": "yes",
    "vehicle_location": "At home in Kothrud",
}
PII_VALUES = ("IN-AUTO-1001", "MH12AB1234", "Rajesh", "Kumar", "9876543210",
              "FC Road", "Pune", "MH1220110012345", "Kothrud", "bumper")


class Clock:
    def __init__(self, start: datetime = T0):
        self.now = start

    def __call__(self) -> datetime:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += timedelta(seconds=seconds)


@pytest.fixture
def store():
    s = SqliteClaimStore(":memory:", today=lambda: TODAY)
    seed_policies(s)
    return s


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def sink():
    return MemorySink()


@pytest.fixture
def flow(store, sink, clock):
    f = ClaimFlow(store, TODAY, sink=sink, call_id="call_test", clock=clock)
    f.start_call(model="claude-test")
    f.mark_consent_given()
    return f


def of_type(sink, type_):
    return [e for e in sink.events if e.type == type_]


def dump(sink) -> str:
    return json.dumps([e.to_dict() for e in sink.events])


# ---- masking -----------------------------------------------------------------


def test_mask_pii_masks_phone_licence_policy_and_keeps_other_keys():
    data = {"caller_phone": "9876543210", "driver_licence": "MH1220110012345",
            "policy_number": "IN-AUTO-1001", "reason_code": "invalid_format", "attempt": 2}
    out = mask_pii(data)
    assert out["caller_phone"] != "9876543210" and out["caller_phone"].endswith("3210")
    assert "MH12201100" not in out["driver_licence"]
    assert out["policy_number"] != "IN-AUTO-1001"
    assert out["reason_code"] == "invalid_format" and out["attempt"] == 2
    assert data["caller_phone"] == "9876543210"  # input not mutated


def test_mask_pii_redacts_phone_and_licence_lookalikes_under_any_key():
    out = mask_pii({"note": "call me on 9876543210 please", "x": {"y": "MH1220110012345"},
                    "ok": "CLM-2026-000001", "speech_id": "speech_ab12cd34ef56"})
    assert "9876543210" not in json.dumps(out)
    assert "MH1220110012345" not in json.dumps(out)
    assert out["ok"] == "CLM-2026-000001"
    assert out["speech_id"] == "speech_ab12cd34ef56"


# ---- event model ---------------------------------------------------------------


def test_event_round_trip_is_json_safe():
    e = Event(call_id="call_1", ts=T0, type=t.FIELD_RECORDED, step="POLICY",
              field="caller_name", data={"ok": True})
    d = json.loads(json.dumps(e.to_dict()))
    assert Event.from_dict(d) == e
    assert Event(call_id="c", ts=T0, type=t.CALL_STARTED).data == {}


def test_event_requires_aware_ts():
    with pytest.raises(ValueError):
        Event(call_id="c", ts=datetime(2026, 1, 1), type=t.CALL_STARTED)


def test_event_types_and_call_id():
    assert {"call_started", "call_ended", "step_entered", "field_recorded", "validation_failed",
            "correction", "escalated", "claim_submitted", "callback_requested", "turn_metrics",
            "llm_usage", "danger_signal"} == set(EVENT_TYPES)
    a, b = new_call_id(), new_call_id()
    assert a != b and a.startswith("call_") and len(a) == len("call_") + 12


# ---- sinks ---------------------------------------------------------------------


def _ev(call_id, ts, type_):
    return Event(call_id=call_id, ts=ts, type=type_)


@pytest.mark.parametrize("kind", ["memory", "file"])
def test_sqlite_sink_and_list_events_filters(kind, tmp_path):
    path = ":memory:" if kind == "memory" else str(tmp_path / "ev.db")
    s = SqliteClaimStore(path)
    sink = SqliteEventSink(s)
    sink.emit(_ev("a", T0, t.CALL_STARTED))
    sink.emit(_ev("a", T0 + timedelta(seconds=5), t.STEP_ENTERED))
    sink.emit(_ev("b", T0 + timedelta(seconds=10), t.CALL_STARTED))
    assert sink.flush(timeout=5)
    assert len(s.list_events()) == 3
    assert [e["call_id"] for e in s.list_events(call_id="a")] == ["a", "a"]
    assert [e["type"] for e in s.list_events(types=[t.CALL_STARTED])] == ["call_started"] * 2
    since = s.list_events(since=T0 + timedelta(seconds=5))
    assert [e["type"] for e in since] == ["step_entered", "call_started"]
    both = s.list_events(since=T0 + timedelta(seconds=1), call_id="a", types=[t.STEP_ENTERED])
    assert len(both) == 1 and Event.from_dict(both[0]).ts == T0 + timedelta(seconds=5)


def test_sqlite_sink_masks_data(store):
    sink = SqliteEventSink(store)
    sink.emit(Event(call_id="a", ts=T0, type=t.CORRECTION, data={"caller_phone": "9876543210"}))
    sink.close()
    assert "9876543210" not in json.dumps(store.list_events())


@pytest.mark.parametrize("kind", ["memory", "file"])
def test_sqlite_sink_is_thread_safe(kind, tmp_path):
    path = ":memory:" if kind == "memory" else str(tmp_path / "ev.db")
    s = SqliteClaimStore(path)
    sink = SqliteEventSink(s)

    def work(n):
        for i in range(20):
            sink.emit(_ev(f"c{n}", T0 + timedelta(seconds=i), t.TURN_METRICS))

    threads = [threading.Thread(target=work, args=(n,)) for n in range(5)]
    for th in threads:
        th.start()
    for th in threads:
        th.join()
    assert sink.flush(timeout=10)
    assert sink.dropped == 0
    assert len(s.list_events()) == 100
    assert len(s.list_events(call_id="c3")) == 20


def test_composite_sink_isolates_failing_sink():
    class Boom:
        def emit(self, event):
            raise RuntimeError("down")

    a, b = MemorySink(), MemorySink()
    CompositeSink(a, Boom(), b).emit(_ev("a", T0, t.CALL_STARTED))
    assert len(a.events) == 1 and len(b.events) == 1
    NullSink().emit(_ev("a", T0, t.CALL_STARTED))


def test_flow_survives_failing_sink(store):
    class Boom:
        def emit(self, event):
            raise RuntimeError("down")

    f = ClaimFlow(store, TODAY, sink=Boom())
    f.mark_consent_given()
    assert f.record("injuries", "no").ok


def test_json_log_line_is_valid_and_masked(caplog):
    e = Event(call_id="a", ts=T0, type=t.CORRECTION, field="caller_phone",
              data={"caller_phone": "9876543210", "ok": True})
    with caplog.at_level(logging.INFO, logger="insurenow.events"):
        emit_json_log(e)
    recs = [r for r in caplog.records if r.name == "insurenow.events"]
    assert len(recs) == 1 and recs[0].levelno == logging.INFO
    line = recs[0].getMessage()
    parsed = json.loads(line)
    assert parsed["type"] == "correction" and parsed["call_id"] == "a"
    assert "9876543210" not in line


# ---- ClaimFlow events ---------------------------------------------------------------


def test_default_flow_has_call_id_and_null_sink(store):
    f = ClaimFlow(store, TODAY)
    assert f.call_id.startswith("call_")


def test_every_event_carries_call_id(flow, sink):
    flow.record("injuries", "no")
    assert sink.events and all(e.call_id == "call_test" for e in sink.events)


def test_bad_registration_emits_validation_failed_without_value(flow, sink):
    flow.record("injuries", "no")
    flow.record("vehicle_registration", "ZZ 99 not a plate 77")
    [ev] = of_type(sink, t.VALIDATION_FAILED)
    assert ev.field == "vehicle_registration"
    assert ev.data["reason_code"] == "invalid_format"
    assert ev.data["attempt"] == 1
    assert "not a plate" not in dump(sink)


def test_reason_codes(flow, sink):
    flow.record("injuries", "no")
    flow.record("policy_number", "IN-AUTO-9999")
    flow.record("policy_number", "IN-AUTO-1002")
    flow.record("policy_number", "IN-AUTO-1001")
    flow.record("vehicle_registration", "MH01ZZ9999")
    flow.record("caller_name", "   ")
    flow.record("loss_date", "2025-01-01")
    flow.record("loss_date", "yesterday-ish")
    flow.record("favourite_colour", "blue")
    codes = [e.data["reason_code"] for e in of_type(sink, t.VALIDATION_FAILED)]
    assert codes == ["policy_not_found", "policy_expired", "vehicle_mismatch", "blank",
                     "outside_period", "unparseable", "unknown_field"]


def test_successful_record_emits_field_recorded_without_value(flow, sink):
    flow.record("injuries", "no")
    flow.record("caller_phone", "9876543210")
    evs = of_type(sink, t.FIELD_RECORDED)
    assert [e.field for e in evs] == ["injuries", "caller_phone"]
    assert all(e.data == {"ok": True} for e in evs)
    assert "9876543210" not in dump(sink)


def test_correction_event(flow, sink):
    flow.record("injuries", "no")
    flow.correct("caller_phone", "12")
    flow.correct("caller_phone", "9876543210")
    evs = of_type(sink, t.CORRECTION)
    assert [(e.field, e.data["ok"]) for e in evs] == [("caller_phone", False), ("caller_phone", True)]


def test_report_danger_emits_escalated_danger(flow, sink):
    flow.record("injuries", "no")
    flow.report_danger("car on fire near 9876543210")
    [ev] = of_type(sink, t.ESCALATED)
    assert ev.data["reason"] == "danger" and ev.data["from_step"] == "POLICY"
    assert "fire" not in dump(sink)


def test_injury_yes_emits_escalated_injury(flow, sink):
    flow.record("injuries", "yes my friend is bleeding")
    [ev] = of_type(sink, t.ESCALATED)
    assert ev.data["reason"] == "injury" and ev.data["from_step"] == "SAFETY"
    assert not ev.data.get("upgraded")


def test_escalation_upgrade_emits_upgraded(flow, sink):
    flow.record("injuries", "no")
    for _ in range(3):
        flow.record("vehicle_registration", "nope")
    flow.report_danger("x")
    flow.report_danger("x")  # no further change: no event
    evs = of_type(sink, t.ESCALATED)
    assert [e.data["reason"] for e in evs] == ["validation", "danger"]
    assert evs[1].data["upgraded"] is True
    assert evs[1].data["previous_reason"] == "validation"


def test_step_entered_exactly_on_change(flow, sink):
    steps = [e.step for e in of_type(sink, t.STEP_ENTERED)]
    assert steps == ["CONSENT", "SAFETY"]
    flow.record("injuries", "no")
    flow.record("policy_number", "IN-AUTO-1001")  # still POLICY
    flow.record("vehicle_registration", "garbage")  # failure, still POLICY
    steps = [e.step for e in of_type(sink, t.STEP_ENTERED)]
    assert steps == ["CONSENT", "SAFETY", "POLICY"]
    flow.report_danger("x")
    assert [e.step for e in of_type(sink, t.STEP_ENTERED)][-1] == "ESCALATED"
    n = len(of_type(sink, t.STEP_ENTERED))
    flow.report_danger("x")
    assert len(of_type(sink, t.STEP_ENTERED)) == n


def _fill(flow):
    for name, value in VALID.items():
        assert flow.record(name, value).ok, name


def test_claim_submitted_has_reference_and_duration(flow, sink, clock):
    _fill(flow)
    flow.read_back()
    clock.advance(125.5)
    ref = flow.confirm_and_submit()
    [ev] = of_type(sink, t.CLAIM_SUBMITTED)
    assert ev.data["reference"] == ref
    assert ev.data["duration_s"] == pytest.approx(125.5)
    assert of_type(sink, t.STEP_ENTERED)[-1].step == "DONE"


def test_request_callback_emits_callback_requested(flow, sink):
    cid = flow.request_callback("distressed", "after 5 pm", "9876543210")
    [ev] = of_type(sink, t.CALLBACK_REQUESTED)
    assert ev.data == {"callback_id": cid, "reason": "distressed"}
    assert of_type(sink, t.ESCALATED)[0].data["reason"] == "distressed"
    assert "9876543210" not in dump(sink)


def test_call_ended_once_with_outcome(flow, sink, clock):
    _fill(flow)
    flow.read_back()
    flow.confirm_and_submit()
    clock.advance(30)
    flow.end_call()
    flow.end_call()
    [ev] = of_type(sink, t.CALL_ENDED)
    assert ev.data == {"duration_s": 30.0, "final_step": "DONE", "completed": True, "abandoned": False,
                       "events_dropped": 0}


def test_call_ended_abandoned(flow, sink):
    flow.record("injuries", "no")
    flow.end_call()
    [ev] = of_type(sink, t.CALL_ENDED)
    assert ev.data["final_step"] == "POLICY"
    assert ev.data["completed"] is False and ev.data["abandoned"] is True


def test_escalated_call_is_not_abandoned(flow, sink):
    flow.record("injuries", "yes, my friend is bleeding")  # no callback booked
    flow.end_call()
    [ev] = of_type(sink, t.CALL_ENDED)
    assert ev.data["completed"] is False and ev.data["abandoned"] is False


def test_happy_path_sequence_has_no_pii(flow, sink):
    _fill(flow)
    flow.read_back()
    flow.confirm_and_submit()
    flow.end_call()
    types = [e.type for e in sink.events]
    assert types[0] == t.CALL_STARTED and sink.events[0].data == {"model": "claude-test"}
    assert types.index(t.CLAIM_SUBMITTED) < types.index(t.CALL_ENDED) == len(types) - 1
    assert types.count(t.FIELD_RECORDED) == len(VALID)
    entered = [e.step for e in of_type(sink, t.STEP_ENTERED)]
    assert entered == ["CONSENT", "SAFETY", "POLICY", "LOSS", "NARRATIVE", "POLICE",
                       "VEHICLE", "CONFIRM", "DONE"]
    blob = dump(sink)
    for v in PII_VALUES:
        assert v not in blob, v
    assert all(e.ts.tzinfo is not None for e in sink.events)


# ---- danger scan ---------------------------------------------------------------


def test_mentions_danger():
    assert mentions_danger("my friend is bleeding") is True
    assert mentions_danger("no one is hurt") is False
    assert mentions_danger("the car is fine") is False


# ---- metrics mapping ---------------------------------------------------------------


def eou(speech_id="sp1"):
    return SimpleNamespace(type="eou_metrics", timestamp=1.0, end_of_utterance_delay=0.4,
                           transcription_delay=0.2, on_user_turn_completed_delay=0.0,
                           speech_id=speech_id, metadata=None)


def llm(speech_id="sp1", ttft=0.6):
    return SimpleNamespace(type="llm_metrics", label="anthropic.LLM", request_id="req1",
                           timestamp=1.0, duration=1.2, ttft=ttft, cancelled=False,
                           completion_tokens=40, prompt_tokens=900, prompt_cached_tokens=0,
                           total_tokens=940, tokens_per_second=30.0, speech_id=speech_id,
                           metadata=SimpleNamespace(model_name="claude-x", model_provider="anthropic"))


def tts(speech_id="sp1"):
    return SimpleNamespace(type="tts_metrics", label="cartesia.TTS", request_id="req2",
                           timestamp=1.0, ttfb=0.25, duration=1.0, audio_duration=3.5,
                           cancelled=False, characters_count=57, streamed=True,
                           segment_id="seg", speech_id=speech_id, metadata=None)


def stt():
    return SimpleNamespace(type="stt_metrics", label="deepgram.STT", request_id="req3",
                           timestamp=1.0, duration=0.0, audio_duration=4.0, streamed=True,
                           metadata=None)


def test_events_from_metrics_eou():
    [ev] = events_from_metrics("c", eou(), lambda: T0, step="POLICY")
    assert ev.type == t.TURN_METRICS and ev.call_id == "c" and ev.step == "POLICY"
    assert ev.data == {"kind": "eou", "speech_id": "sp1", "eou_delay_ms": 400.0,
                       "transcription_delay_ms": 200.0}


def test_events_from_metrics_llm_gives_turn_and_usage():
    turn, usage = events_from_metrics("c", llm(), lambda: T0, model="fallback")
    assert turn.type == t.TURN_METRICS
    assert turn.data == {"kind": "llm", "speech_id": "sp1", "request_id": "req1", "llm_ttft_ms": 600.0}
    assert usage.type == t.LLM_USAGE
    assert usage.data == {"model": "claude-x", "provider": "anthropic", "prompt_tokens": 900,
                          "completion_tokens": 40, "prompt_cached_tokens": 0,
                          "speech_id": "sp1", "request_id": "req1"}


def test_events_from_metrics_llm_without_first_token():
    turn, _ = events_from_metrics("c", llm(ttft=-1), lambda: T0)
    assert "llm_ttft_ms" not in turn.data


def test_events_from_metrics_tts_stt_and_unknown():
    [ev] = events_from_metrics("c", tts(), lambda: T0)
    assert ev.data == {"kind": "tts", "speech_id": "sp1", "request_id": "req2", "tts_ttfb_ms": 250.0,
                       "tts_chars": 57, "tts_audio_s": 3.5}
    [ev] = events_from_metrics("c", stt(), lambda: T0)
    assert ev.data == {"kind": "stt", "request_id": "req3", "stt_audio_s": 4.0}
    assert events_from_metrics("c", SimpleNamespace(type="vad_metrics"), lambda: T0) == []


def test_mapper_map_emits_components_only():
    m = MetricsMapper("c", lambda: T0, model="m")
    out = m.map(eou()) + m.map(llm()) + m.map(tts())
    assert all(e.data.get("kind") != "turn" for e in out)


def _turn(ev):
    assert ev.type == t.TURN_METRICS and ev.data["kind"] == "turn"
    return ev.data


def test_turn_summary_prefers_e2e_latency():
    m = MetricsMapper("c", lambda: T0)
    for x in (eou(), llm(), llm(ttft=0.9), tts(), tts()):
        m.map(x)
    d = _turn(m.finish_speech("sp1", e2e_latency_s=1.8, source="generate_reply", spoke=True))
    assert d == {"kind": "turn", "speech_id": "sp1", "source": "generate_reply", "spoke": True,
                 "interrupted": False, "eou_delay_ms": 400.0, "llm_ttft_ms": 600.0,
                 "tts_ttfb_ms": 250.0, "response_latency_ms": 1800.0, "latency_source": "e2e"}
    assert m.finish_speech("sp1", e2e_latency_s=1.8) is None  # at most once per speech


def test_turn_summary_falls_back_to_components():
    m = MetricsMapper("c", lambda: T0)
    for x in (eou(), llm(), tts()):
        m.map(x)
    d = _turn(m.finish_speech("sp1"))
    assert d["response_latency_ms"] == 1250.0 and d["latency_source"] == "components"


def test_turn_summary_unknown_when_eou_not_detected_or_missing():
    m = MetricsMapper("c", lambda: T0)
    zero = eou()
    zero.end_of_utterance_delay = 0.0
    for x in (zero, llm(), tts()):
        m.map(x)
    d = _turn(m.finish_speech("sp1"))
    assert d["response_latency_ms"] is None and d["latency_source"] is None
    m.map(eou("sp2"))  # interrupted: no LLM / TTS
    d = _turn(m.finish_speech("sp2", interrupted=True, spoke=False))
    assert d["response_latency_ms"] is None and d["interrupted"] is True
    assert "llm_ttft_ms" not in d


def test_metrics_with_real_livekit_classes():
    from livekit.agents.metrics import EOUMetrics, LLMMetrics, TTSMetrics

    e = EOUMetrics(timestamp=1.0, end_of_utterance_delay=0.1, transcription_delay=0.05,
                   on_user_turn_completed_delay=0.0, speech_id="s")
    lm = LLMMetrics(label="l", request_id="r", timestamp=1.0, duration=1.0, ttft=0.3,
                    cancelled=False, completion_tokens=1, prompt_tokens=2, prompt_cached_tokens=1,
                    total_tokens=3, tokens_per_second=1.0, speech_id="s")
    ts = TTSMetrics(label="t", request_id="r2", timestamp=1.0, ttfb=0.2, duration=1.0,
                    audio_duration=1.0, cancelled=False, characters_count=5, streamed=True,
                    speech_id="s")
    m = MetricsMapper("c", lambda: T0, model="fallback")
    out = m.map(e) + m.map(lm) + m.map(ts)
    usage = [x for x in out if x.type == t.LLM_USAGE][0]
    assert usage.data["model"] == "fallback" and usage.data["prompt_cached_tokens"] == 1
    assert _turn(m.finish_speech("s"))["response_latency_ms"] == pytest.approx(600.0)


def test_stt_tts_events_carry_model_and_provider_when_exposed():
    x = tts()
    x.metadata = SimpleNamespace(model_name="sonic-2", model_provider="cartesia")
    [ev] = events_from_metrics("c", x, lambda: T0)
    assert ev.data["model"] == "sonic-2" and ev.data["provider"] == "cartesia"


# ---- async writer ---------------------------------------------------------------


def test_sqlite_sink_emit_does_not_block_and_drops_oldest_on_overflow(store):
    sink = SqliteEventSink(store, maxsize=3, start=False)
    for i in range(5):
        sink.emit(_ev(f"c{i}", T0, t.TURN_METRICS))
    assert sink.dropped == 2
    assert store.list_events() == []  # nothing written until the writer runs
    sink.start()
    assert sink.flush(timeout=5)
    assert [e["call_id"] for e in store.list_events()] == ["c2", "c3", "c4"]
    sink.close()


def test_sqlite_sink_swallows_and_counts_write_failures():
    class Broken:
        def add_event(self, event, busy_timeout_s=None):
            raise RuntimeError("locked")

    sink = SqliteEventSink(Broken(), retry_delay_s=0)
    sink.emit(_ev("a", T0, t.CALL_STARTED))
    assert sink.flush(timeout=5)
    assert sink.failed == 1
    sink.close()


def test_call_ended_reports_dropped_events(store, clock):
    class Lossy(MemorySink):
        dropped = 7

    s = Lossy()
    f = ClaimFlow(store, TODAY, sink=CompositeSink(s, MemorySink()), clock=clock)
    f.start_call()
    f.end_call()
    assert of_type(s, t.CALL_ENDED)[0].data["events_dropped"] == 7


# ---- PII through every sink -----------------------------------------------------------


@pytest.fixture
def all_sinks(store, clock, caplog):
    mem, db = MemorySink(), SqliteEventSink(store)
    f = ClaimFlow(store, TODAY, sink=CompositeSink(mem, db, t.JsonLogSink()), clock=clock)
    caplog.set_level(logging.INFO, logger="insurenow.events")
    f.start_call(model="m")
    f.mark_consent_given()

    def blobs():
        db.flush(timeout=5)
        logs = "\n".join(r.getMessage() for r in caplog.records if r.name == "insurenow.events")
        return {"memory": json.dumps([e.to_dict() for e in mem.events]),
                "rows": json.dumps(store.list_events()), "log": logs}

    yield f, mem, blobs
    db.close()


LEAKY = ("Rajesh", "Kumar", "IN-AUTO-1001", "9876543210", "98765", "after 5")


def test_callback_free_text_reason_never_reaches_events(all_sinks, store):
    f, mem, blobs = all_sinks
    f.record("injuries", "no")
    f.request_callback("Rajesh Kumar policy IN-AUTO-1001 angry, call 9876543210",
                       "after 5 pm", "9876543210")
    assert f.escalation_reason == "distressed"
    assert store.list_callbacks()[0]["reason"] == "distressed"
    assert [e.data["reason"] for e in mem.events if e.type == t.CALLBACK_REQUESTED] == ["distressed"]
    for where, blob in blobs().items():
        assert blob.count('"call_') >= 1
        for v in LEAKY:
            assert v not in blob, (where, v)


def test_correct_unknown_field_name_never_reaches_events(all_sinks):
    f, mem, blobs = all_sinks
    f.record("injuries", "no")
    f.correct("call me 9876543210 Rajesh Kumar IN-AUTO-1001", "x")
    [ev] = [e for e in mem.events if e.type == t.CORRECTION]
    assert ev.field is None and ev.data == {"ok": False}
    for where, blob in blobs().items():
        for v in LEAKY:
            assert v not in blob, (where, v)


@pytest.mark.parametrize("text,code", [
    ("caller_request", "caller_request"), ("Out-of-scope", "out_of_scope"),
    (" Coverage Question ", "coverage_question"), ("wants to speak to a human", "caller_request"),
    ("very upset", "distressed"), ("asked for a quote", "out_of_scope"),
    ("billing", "out_of_scope"), ("will the payout be approved", "coverage_question"),
    ("Rajesh 9876543210", "other"), ("", "other"), ("danger", "danger"), ("injury", "injury"),
])
def test_normalise_reason(text, code):
    from insurenow.flow import ESCALATION_REASONS, normalise_reason

    assert normalise_reason(text) == code
    assert code in ESCALATION_REASONS


def test_every_validator_and_handler_reason_has_a_specific_code(flow, sink):
    flow.record("injuries", "maybe")  # unclear safety answer
    flow.record("injuries", "no")
    flow.record("caller_phone", "12345")
    flow.record("driver_licence", "XX12")
    flow.record("driver_is_insured", "perhaps")
    flow.record("loss_type", "something odd")
    flow.record("loss_date", "2026-12-25")
    codes = [e.data["reason_code"] for e in of_type(sink, t.VALIDATION_FAILED)]
    assert codes == ["unparseable", "invalid_format", "invalid_format", "unparseable",
                     "unparseable", "future_date"]


def test_already_submitted_code(flow, sink):
    _fill(flow)
    flow.read_back()
    flow.confirm_and_submit()
    flow.record("caller_name", "Someone")
    assert of_type(sink, t.VALIDATION_FAILED)[-1].data == {"reason_code": "already_submitted", "attempt": 0}


def test_event_step_is_the_step_the_call_was_in(flow, sink):
    flow.record("injuries", "no")
    [ev] = of_type(sink, t.FIELD_RECORDED)
    assert ev.step == "SAFETY"
    assert of_type(sink, t.STEP_ENTERED)[-1].step == "POLICY"


def test_unknown_field_name_is_not_emitted(flow, sink):
    flow.record("call me on 9876543210", "x")
    [ev] = of_type(sink, t.VALIDATION_FAILED)
    assert ev.field is None and ev.data["reason_code"] == "unknown_field"
    assert "9876543210" not in dump(sink)
