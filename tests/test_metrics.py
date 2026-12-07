"""KPI, funnel and target aggregation over the Task 9 event stream (metrics.py)."""

from datetime import date, datetime, timedelta, timezone

import pytest

from insurenow import metrics as m
from insurenow import telemetry as t
from insurenow.flow import ClaimFlow
from insurenow.metrics import (
    CostRates,
    Targets,
    funnel,
    kpi_summary,
    latency_series,
    load_cost_rates,
    overall_status,
    percentile,
    recent_calls,
    target_status,
)
from insurenow.store import SqliteClaimStore, seed_policies
from insurenow.telemetry import Event, MemorySink, SqliteEventSink

T0 = datetime(2026, 11, 5, 10, 0, 0, tzinfo=timezone.utc)
STAGES = ["CONSENT", "SAFETY", "POLICY", "LOSS", "NARRATIVE", "POLICE", "VEHICLE", "CONFIRM", "DONE"]


# ---- factories ------------------------------------------------------------------


def ev(call_id, type_, at=0.0, step=None, field=None, start=T0, **data):
    return Event(call_id, start + timedelta(seconds=at), type_, step=step, field=field, data=data)


def started(cid, at=0.0, start=T0):
    return [ev(cid, t.CALL_STARTED, at, start=start, model="m"),
            ev(cid, t.STEP_ENTERED, at, step="CONSENT", start=start)]


def steps(cid, names, at=1.0, start=T0):
    return [ev(cid, t.STEP_ENTERED, at + i * 0.01, step=n, start=start) for i, n in enumerate(names)]


def submitted(cid, at=50.0, start=T0):
    return [ev(cid, t.CLAIM_SUBMITTED, at, step="CONFIRM", start=start, reference="CLM-1", duration_s=at),
            ev(cid, t.STEP_ENTERED, at, step="DONE", start=start)]


def ended(cid, at=60.0, *, completed=False, abandoned=False, final_step="DONE", dropped=0,
          duration=None, start=T0):
    return [ev(cid, t.CALL_ENDED, at, step=final_step, start=start,
               duration_s=at if duration is None else duration, final_step=final_step,
               completed=completed, abandoned=abandoned, events_dropped=dropped)]


def escalated(cid, reason, at=10.0, from_step="POLICY", upgraded_from=None, start=T0):
    data = {"reason": reason, "from_step": from_step}
    if upgraded_from:
        data.update(upgraded=True, previous_reason=upgraded_from, from_step="ESCALATED")
    return [Event(cid, start + timedelta(seconds=at), t.ESCALATED, step=data["from_step"], data=data)]


def turn(cid, latency, at=5.0, spoke=True, source="generate_reply", start=T0):
    return ev(cid, t.TURN_METRICS, at, start=start, kind="turn", speech_id=f"sp_{at}", source=source,
              spoke=spoke, interrupted=False, response_latency_ms=latency,
              latency_source=None if latency is None else "e2e")


def completed_call(cid, at_start=0.0):
    s = T0 + timedelta(seconds=at_start)
    return [*started(cid, start=s), *steps(cid, STAGES[1:-1], start=s), *submitted(cid, start=s),
            *ended(cid, completed=True, start=s)]


# ---- percentile ------------------------------------------------------------------


def test_percentile_nearest_rank():
    vals = list(range(1, 21))  # 1..20
    assert percentile(vals, 95) == 19  # ceil(0.95*20) = 19th
    assert percentile(vals, 50) == 10
    assert percentile(vals, 100) == 20
    assert percentile(vals, 0) == 1
    assert percentile([5.0], 95) == 5.0
    assert percentile([3, 1, 2], 50) == 2  # unsorted input
    assert percentile([], 50) is None
    with pytest.raises(ValueError):
        percentile([1], 101)


# ---- completion / escalation / abandon ------------------------------------------


def test_completion_rate_ten_calls_seven_submitted():
    events = []
    for i in range(7):
        events += completed_call(f"c{i}")
    for i in range(7, 10):
        events += [*started(f"c{i}"), *ended(f"c{i}", abandoned=True, final_step="POLICY")]
    s = kpi_summary(events)
    assert s.calls == 10 and s.completed_calls == 7
    assert s.completion_rate == pytest.approx(0.7)
    assert s.abandon_calls == 3 and s.abandon_rate == pytest.approx(0.3)
    assert target_status(s)["completion_rate"].status == "pass"


def test_abandon_rate_excludes_escalated_and_in_progress():
    events = [
        *started("a"), *ended("a", abandoned=True, final_step="POLICY"),  # abandoned
        *started("b"), *escalated("b", "distressed"), *ended("b", final_step="ESCALATED"),
        *started("c"),  # in progress
        *completed_call("d"),
    ]
    s = kpi_summary(events)
    assert s.abandon_calls == 1 and s.abandon_rate == pytest.approx(0.25)
    assert s.escalated_calls == 1 and s.escalation_rate == pytest.approx(0.25)


def test_escalation_reasons_use_final_reason():
    events = [
        *started("a"), *escalated("a", "validation", at=5), *escalated("a", "injury", at=6, upgraded_from="validation"),
        *escalated("a", "danger", at=7, upgraded_from="injury"),
        *started("b"), *escalated("b", "caller_request"),
        *started("c"), *escalated("c", "caller_request"),
        *started("d"), *escalated("d", "free text not a code"),
    ]
    s = kpi_summary(events)
    assert s.escalated_calls == 4
    assert s.escalation_reasons == {"danger": 1, "caller_request": 2, "other": 1}


def test_callback_after_submission_is_not_an_escalation():
    events = [*completed_call("a")]
    events += escalated("a", "caller_request", at=55, from_step="DONE")
    s = kpi_summary(events)
    assert s.completed_calls == 1 and s.escalated_calls == 0 and s.escalation_reasons == {}
    assert funnel(events)[-1].calls_reached == 1


# ---- danger recall ---------------------------------------------------------------


def test_danger_signal_without_emergency_escalation_lowers_recall_and_fails_target():
    events = [
        *started("a"), ev("a", t.DANGER_SIGNAL, 3), *escalated("a", "injury"),
        *started("b"), ev("b", t.DANGER_SIGNAL, 3), *escalated("b", "caller_request"),  # wrong reason
        *started("c"), ev("c", t.DANGER_SIGNAL, 3), ev("c", t.DANGER_SIGNAL, 4),  # never escalated
        *started("d"), *escalated("d", "danger"),  # no signal: not in the denominator
    ]
    s = kpi_summary(events)
    assert s.danger_calls == 3 and s.danger_escalated_calls == 1
    assert s.danger_escalation_recall == pytest.approx(1 / 3)
    res = target_status(s)
    assert res["danger_escalation_recall"].status == "fail"
    assert overall_status(res) == "fail"


def test_recall_counts_an_upgraded_escalation():
    events = [*started("a"), ev("a", t.DANGER_SIGNAL, 3), *escalated("a", "validation", at=2),
              *escalated("a", "injury", at=4, upgraded_from="validation")]
    s = kpi_summary(events)
    assert s.danger_escalation_recall == 1.0
    assert target_status(s)["danger_escalation_recall"].status == "pass"


def test_no_danger_calls_gives_none_and_no_data_not_pass():
    s = kpi_summary(completed_call("a"))
    assert s.danger_calls == 0 and s.danger_escalation_recall is None
    r = target_status(s)["danger_escalation_recall"]
    assert r.status == "no_data" and r.value is None


# ---- funnel ------------------------------------------------------------------------


def test_funnel_skipped_steps_and_reentry_dedupe():
    events = [
        # skips LOSS (multi-fact answer) and stops at NARRATIVE
        *started("a"), *steps("a", ["SAFETY", "POLICY", "NARRATIVE"]),
        # re-enters: CONFIRM -> NARRATIVE -> CONFIRM, then submits
        *started("b"), *steps("b", ["SAFETY", "POLICY", "LOSS", "NARRATIVE", "POLICE", "VEHICLE",
                                    "CONFIRM", "NARRATIVE", "CONFIRM"]), *submitted("b"),
        # only consent, then escalates (ESCALATED is not a stage)
        *started("c"), *escalated("c", "danger"), ev("c", t.STEP_ENTERED, 11, step="ESCALATED"),
        # DONE via claim_submitted only
        *started("d"), *steps("d", ["CONFIRM"]),
        ev("d", t.CLAIM_SUBMITTED, 40, reference="CLM-2", duration_s=40.0),
    ]
    stages = funnel(events)
    assert [s.step for s in stages] == STAGES
    reached = {s.step: s.calls_reached for s in stages}
    assert reached == {"CONSENT": 4, "SAFETY": 3, "POLICY": 3, "LOSS": 3, "NARRATIVE": 3,
                       "POLICE": 2, "VEHICLE": 2, "CONFIRM": 2, "DONE": 2}
    assert stages[0].pct_of_calls == 1.0 and stages[0].dropoff_from_previous == 0
    assert stages[1].dropoff_from_previous == 1
    assert stages[5].dropoff_from_previous == 1 and stages[5].pct_of_calls == 0.5


def test_funnel_empty():
    stages = funnel([])
    assert len(stages) == 9 and all(s.calls_reached == 0 and s.pct_of_calls == 0.0 for s in stages)


# ---- latency -----------------------------------------------------------------------


def test_p95_nearest_rank_excludes_unspoken_and_missing_latency():
    events = [*started("a")]
    events += [turn("a", float(v), at=v) for v in range(100, 2100, 100)]  # 100..2000, 20 samples
    events.append(turn("a", 99999.0, at=1, spoke=False))  # discarded preemptive turn
    events.append(turn("a", None, at=2, source="say"))  # greeting, no latency
    events.append(turn("a", 88888.0, at=3, spoke=None))
    s = kpi_summary(events)
    assert s.latency_samples == 20
    assert s.p95_response_latency_ms == 1900.0
    assert s.p50_response_latency_ms == 1000.0
    res = target_status(s)["p95_response_latency_ms"]
    assert res.status == "fail" and res.value == 1900.0


def test_latency_breakdown_from_component_events():
    events = [*started("a"),
              ev("a", t.TURN_METRICS, 1, kind="eou", eou_delay_ms=200.0, transcription_delay_ms=50.0),
              ev("a", t.TURN_METRICS, 2, kind="eou", eou_delay_ms=0.0, transcription_delay_ms=30.0),
              ev("a", t.TURN_METRICS, 3, kind="eou", eou_delay_ms=400.0, transcription_delay_ms=70.0),
              ev("a", t.TURN_METRICS, 4, kind="llm", llm_ttft_ms=300.0),
              ev("a", t.TURN_METRICS, 5, kind="llm"),  # no first token
              ev("a", t.TURN_METRICS, 6, kind="tts", tts_ttfb_ms=120.0, tts_chars=40, tts_audio_s=2.0)]
    s = kpi_summary(events)
    assert s.latency_breakdown_ms == {"eou_delay_ms": 200.0,  # 0.0 = not detected, excluded
                                      "transcription_delay_ms": 50.0,
                                      "llm_ttft_ms": 300.0, "tts_ttfb_ms": 120.0}
    assert s.p95_response_latency_ms is None and s.latency_samples == 0
    assert target_status(s)["p95_response_latency_ms"].status == "no_data"


# ---- fields / corrections -----------------------------------------------------------


def test_field_failure_rate_retries_and_correction_rate():
    events = [
        *started("a"),
        ev("a", t.VALIDATION_FAILED, 1, field="policy_number", reason_code="policy_not_found", attempt=1),
        ev("a", t.VALIDATION_FAILED, 2, field="policy_number", reason_code="invalid_format", attempt=2),
        ev("a", t.FIELD_RECORDED, 3, field="policy_number", ok=True),
        ev("a", t.FIELD_RECORDED, 4, field="caller_phone", ok=True),
        ev("a", t.VALIDATION_FAILED, 5, field=None, reason_code="unknown_field", attempt=0),
        ev("a", t.FIELD_RECORDED, 6, field="caller_phone", ok=True),
        ev("a", t.CORRECTION, 6, field="caller_phone", ok=True),
        *started("b"),
        ev("b", t.VALIDATION_FAILED, 1, field="caller_phone", reason_code="invalid_format", attempt=1),
        ev("b", t.FIELD_RECORDED, 2, field="caller_phone", ok=True),
        ev("b", t.CORRECTION, 3, field=None, ok=False),
        ev("b", t.CORRECTION, 4, field="loss_date", ok=True),
        *started("c"),  # no failures at all
    ]
    s = kpi_summary(events)
    assert s.field_failure_rate_by_field == {"policy_number": pytest.approx(2 / 3),
                                             "caller_phone": pytest.approx(1 / 4)}
    # calls with >= 1 validation_failed: a (3 incl. unknown_field), b (1) -> 2.0
    assert s.avg_validation_retries == pytest.approx(2.0)
    assert s.correction_rate == pytest.approx(3 / 3)


# ---- duration ----------------------------------------------------------------------


def test_avg_duration_excludes_calls_without_usable_call_ended():
    events = [*started("a"), *ended("a", at=100, duration=90.0, final_step="POLICY", abandoned=True),
              *started("b"), ev("b", t.FIELD_RECORDED, 30, field="caller_name", ok=True),  # in progress
              *started("c"), ev("c", t.CALL_ENDED, 40, final_step="POLICY", duration_s="long", abandoned=True)]
    s = kpi_summary(events)
    assert s.avg_call_duration_s == pytest.approx(90.0)  # b and c have no usable duration_s
    assert s.in_progress_calls == 1
    by = {r.call_id: r for r in recent_calls(events)}
    assert by["a"].duration_s == 90.0 and by["b"].duration_s is None and by["c"].duration_s is None
    assert by["b"].outcome == "in_progress"


def test_avg_duration_none_when_no_call_ended():
    s = kpi_summary([*started("a"), ev("a", t.FIELD_RECORDED, 30, field="caller_name", ok=True)])
    assert s.calls == 1 and s.avg_call_duration_s is None


def test_in_progress_calls_stay_in_denominators():
    events = [*completed_call("a"), *started("b"), *started("c"), *escalated("c", "distressed")]
    s = kpi_summary(events)
    assert s.in_progress_calls == 2  # b and c have no call_ended
    assert s.calls == 3
    assert s.completion_rate == pytest.approx(1 / 3) and s.escalation_rate == pytest.approx(1 / 3)
    assert kpi_summary([]).in_progress_calls == 0


# ---- tokens / cost -----------------------------------------------------------------


def _usage_events():
    return [
        *started("a"), *ended("a", at=120, completed=True),
        ev("a", t.LLM_USAGE, 1, model="m", prompt_tokens=1000, completion_tokens=100, prompt_cached_tokens=400),
        ev("a", t.LLM_USAGE, 2, model="m", prompt_tokens=1000, completion_tokens=100, prompt_cached_tokens=0),
        ev("a", t.TURN_METRICS, 3, kind="stt", stt_audio_s=60.0),
        ev("a", t.TURN_METRICS, 4, kind="tts", tts_chars=500, tts_audio_s=10.0),
        *started("b"), *ended("b", at=60, abandoned=True, final_step="POLICY"),
        ev("b", t.TURN_METRICS, 3, kind="stt", stt_audio_s=60.0),
        ev("b", t.TURN_METRICS, 4, kind="tts", tts_chars=1500, tts_audio_s=10.0),
    ]


def test_tokens_and_usage_per_call():
    s = kpi_summary(_usage_events())
    assert s.prompt_tokens_per_call == pytest.approx(1000.0)
    assert s.completion_tokens_per_call == pytest.approx(100.0)
    assert s.tokens_per_call == pytest.approx(1100.0)
    assert s.stt_audio_s_per_call == pytest.approx(60.0)
    assert s.tts_chars_per_call == pytest.approx(1000.0)


def test_cost_incomplete_when_llm_rates_unset():
    s = kpi_summary(_usage_events())  # default rates: Deepgram only
    assert s.est_cost_complete is False
    assert s.est_cost_per_call == pytest.approx(0.0077)  # 1 audio minute per call
    r = target_status(s, Targets(cost_per_call_max=1.0))["cost_per_call"]
    assert r.status == "no_data"  # an incomplete estimate never passes
    r = target_status(s, Targets(cost_per_call_max=0.001))["cost_per_call"]
    assert r.status == "fail"  # even the partial cost is over


def test_cost_complete_when_llm_rates_set():
    rates = CostRates(deepgram_per_audio_minute=0.01, tts_per_1k_chars=0.1, llm_input_per_mtok=1.0,
                      llm_output_per_mtok=5.0, llm_cached_input_per_mtok=0.1, livekit_per_agent_minute=0.02)
    s = kpi_summary(_usage_events(), rates=rates)
    assert s.est_cost_complete is True
    # call a: stt 0.01 + tts 0.05 + uncached 1600*1e-6 + cached 400*0.1e-6 + out 200*5e-6 + 2 min*0.02
    a = 0.01 + 0.05 + 0.0016 + 0.00004 + 0.001 + 0.04
    # call b: stt 0.01 + tts 0.15 + 1 min * 0.02
    b = 0.01 + 0.15 + 0.02
    assert s.est_cost_per_call == pytest.approx((a + b) / 2)
    assert target_status(s, Targets(cost_per_call_max=1.0))["cost_per_call"].status == "pass"
    assert target_status(s)["cost_per_call"].status == "no_data"  # no ceiling configured


def test_cost_none_without_usage():
    s = kpi_summary(completed_call("a"))
    assert s.est_cost_per_call is None and s.tokens_per_call == 0.0
    assert target_status(s, Targets(cost_per_call_max=1.0))["cost_per_call"].status == "no_data"


def test_load_cost_rates_parses_and_falls_back():
    r = load_cost_rates({"COST_DEEPGRAM_PER_MIN": "0.01", "COST_TTS_PER_1K_CHARS": "0.03",
                         "COST_LLM_INPUT_PER_MTOK": "1", "COST_LLM_OUTPUT_PER_MTOK": "5",
                         "COST_LLM_CACHED_INPUT_PER_MTOK": "0.1", "COST_LIVEKIT_PER_AGENT_MIN": "0.01"})
    assert r == CostRates(0.01, 0.03, 1.0, 5.0, 0.1, 0.01)
    bad = load_cost_rates({"COST_DEEPGRAM_PER_MIN": "abc", "COST_TTS_PER_1K_CHARS": "-1",
                           "COST_LLM_INPUT_PER_MTOK": "nan", "COST_LLM_OUTPUT_PER_MTOK": "",
                           "COST_LIVEKIT_PER_AGENT_MIN": "inf"})
    assert bad == CostRates()
    assert load_cost_rates({}) == CostRates()
    assert CostRates().deepgram_per_audio_minute == 0.0077


# ---- target status -----------------------------------------------------------------


def _results(**statuses):
    R = m.TargetResult
    base = {"completion_rate": "pass", "danger_escalation_recall": "pass",
            "p95_response_latency_ms": "pass", "cost_per_call": "pass"}
    base.update(statuses)
    return {k: R(v, None if v == "no_data" else 1.0, 1.0, "") for k, v in base.items()}


def test_overall_status_all_pass():
    assert overall_status(_results()) == "pass"


@pytest.mark.parametrize("key", ["completion_rate", "danger_escalation_recall", "p95_response_latency_ms"])
def test_overall_status_mandatory_no_data_blocks_pass(key):
    assert overall_status(_results(**{key: "no_data"})) == "no_data"


def test_overall_status_fail_beats_no_data():
    assert overall_status(_results(completion_rate="fail", danger_escalation_recall="no_data")) == "fail"
    assert overall_status(_results(cost_per_call="fail", p95_response_latency_ms="no_data")) == "fail"


def test_overall_status_optional_cost():
    assert overall_status(_results(cost_per_call="no_data")) == "pass"  # cost is optional
    assert overall_status(_results(cost_per_call="fail")) == "fail"


def test_overall_status_only_one_mandatory_measured_is_not_pass():
    # completion pass, recall and latency unmeasured (the review's case)
    s = kpi_summary(completed_call("a"))
    res = target_status(s)
    assert res["completion_rate"].status == "pass"
    assert overall_status(res) == "no_data"
    assert overall_status({}) == "no_data"


def test_target_status_keys_and_pass():
    events = [*completed_call("a"), ev("a", t.DANGER_SIGNAL, 2), *escalated("a", "injury", at=3)]
    events += [turn("a", 800.0)]
    s = kpi_summary(events)
    res = target_status(s, Targets(cost_per_call_max=None))
    assert set(res) == {"completion_rate", "danger_escalation_recall", "p95_response_latency_ms", "cost_per_call"}
    assert res["completion_rate"].status == "pass"
    assert res["danger_escalation_recall"].status == "pass"
    assert res["p95_response_latency_ms"].status == "pass" and res["p95_response_latency_ms"].target == 1500.0
    assert overall_status(res) == "pass"


# ---- filtering / robustness --------------------------------------------------------


def test_since_filters_calls_by_start_and_keeps_all_their_events():
    old = T0 - timedelta(hours=2)
    events = [*started("old", start=old), *submitted("old", start=old),
              *started("new"), ev("new", t.FIELD_RECORDED, 7200, field="caller_name", ok=True, start=old),
              *ended("new", at=30, abandoned=True, final_step="POLICY")]
    s = kpi_summary(events, since=T0)
    assert s.calls == 1 and s.completed_calls == 0 and s.abandon_calls == 1
    assert kpi_summary(events).calls == 2
    assert funnel(events, since=T0)[0].calls_reached == 1


def test_orphan_calls_ignored_but_counted():
    events = [*completed_call("a"), ev("ghost", t.CLAIM_SUBMITTED, 5, reference="X", duration_s=5.0),
              ev("ghost", t.STEP_ENTERED, 5, step="DONE")]
    s = kpi_summary(events)
    assert s.calls == 1 and s.completed_calls == 1 and s.orphan_calls == 1
    assert funnel(events)[-1].calls_reached == 1


def test_malformed_and_unknown_events_are_ignored():
    good = completed_call("a")
    junk = [
        None, 42, "x", {}, {"call_id": "a"}, {"call_id": "a", "type": "call_started", "ts": "not a date"},
        {"call_id": "", "type": "call_started", "ts": "2026-11-05T10:00:00+00:00"},
        {"call_id": "a", "type": "mystery", "ts": "2026-11-05T10:00:00+00:00", "data": {}},
        {"call_id": "a", "type": "escalated", "ts": "2026-11-05T10:00:01+00:00", "data": "not a dict"},
        {"call_id": 7, "type": "call_started", "ts": "2026-11-05T10:00:00+00:00"},
        {"call_id": "a", "type": "turn_metrics", "ts": "2026-11-05T10:00:02+00:00",
         "data": {"kind": "turn", "spoke": True, "response_latency_ms": "fast"}},
        {"call_id": "a", "type": "llm_usage", "ts": "2026-11-05T10:00:02+00:00",
         "data": {"prompt_tokens": "lots", "completion_tokens": None}},
        {"call_id": "a", "type": "call_ended", "ts": "2026-11-05T10:00:03+00:00",
         "data": {"duration_s": "long", "events_dropped": "some"}},
    ]
    s = kpi_summary([*junk[:6], *good, *junk[6:]])
    assert s.calls == 1 and s.completed_calls == 1 and s.escalated_calls == 0
    assert s.latency_samples == 0 and s.tokens_per_call == 0.0 and s.events_dropped_total == 0
    assert funnel(junk)[0].calls_reached == 0
    assert recent_calls(junk) == []
    assert latency_series(junk, timedelta(minutes=1)) == []


def test_empty_input_returns_zeros_and_none():
    s = kpi_summary([])
    assert s.calls == 0 and s.completion_rate == 0.0 and s.escalation_rate == 0.0
    assert s.abandon_rate == 0.0 and s.correction_rate == 0.0 and s.tokens_per_call == 0.0
    assert s.avg_call_duration_s is None and s.avg_validation_retries is None
    assert s.p50_response_latency_ms is None and s.p95_response_latency_ms is None
    assert s.est_cost_per_call is None and s.danger_escalation_recall is None
    assert s.field_failure_rate_by_field == {} and s.escalation_reasons == {}
    assert s.latency_breakdown_ms == {"eou_delay_ms": None, "transcription_delay_ms": None,
                                      "llm_ttft_ms": None, "tts_ttfb_ms": None}
    res = target_status(s)
    assert {r.status for r in res.values()} == {"no_data"}
    assert overall_status(res) == "no_data"


def test_events_dropped_total():
    events = [*started("a"), *ended("a", dropped=3, abandoned=True), *started("b"), *ended("b", dropped=2)]
    assert kpi_summary(events).events_dropped_total == 5


# ---- dashboard helpers -------------------------------------------------------------


def test_latency_series_buckets():
    events = [*started("a"), turn("a", 100.0, at=10), turn("a", 300.0, at=50), turn("a", 200.0, at=30),
              turn("a", 900.0, at=70), turn("a", 5000.0, at=80, spoke=False),
              *started("b", at=0), turn("b", 400.0, at=130)]
    pts = latency_series(events, timedelta(minutes=1))
    assert [(p.bucket_start, p.n, p.p50, p.p95) for p in pts] == [
        ("2026-11-05T10:00:00.000000+00:00", 3, 200.0, 300.0),
        ("2026-11-05T10:01:00.000000+00:00", 1, 900.0, 900.0),
        ("2026-11-05T10:02:00.000000+00:00", 1, 400.0, 400.0),
    ]
    with pytest.raises(ValueError):
        latency_series(events, timedelta(0))


def test_recent_calls_ordering_and_outcomes():
    events = [
        *completed_call("done", at_start=0),
        *started("esc", at=100), *escalated("esc", "validation", at=110),
        *escalated("esc", "danger", at=112, upgraded_from="validation"),
        *ended("esc", at=120, duration=20.0, final_step="ESCALATED"),
        *started("gone", at=200), *steps("gone", ["SAFETY", "POLICY"], at=201),
        *ended("gone", at=230, duration=30.0, final_step="POLICY", abandoned=True, dropped=1),
        *started("live", at=300), turn("live", 500.0, at=301), turn("live", None, at=302, source="say"),
        turn("live", 700.0, at=303, spoke=False),
    ]
    rows = recent_calls(events)
    assert [r.call_id for r in rows] == ["live", "gone", "esc", "done"]
    by = {r.call_id: r for r in rows}
    assert by["done"].outcome == "completed" and by["done"].final_step == "DONE"
    assert by["done"].furthest_step == "DONE" and by["done"].duration_s == 60.0
    assert by["esc"].outcome == "escalated" and by["esc"].escalation_reason == "danger"
    assert by["esc"].final_step == "ESCALATED" and by["esc"].furthest_step == "CONSENT"
    assert by["gone"].outcome == "abandoned" and by["gone"].events_dropped == 1
    assert by["gone"].furthest_step == "POLICY"
    assert by["live"].outcome == "in_progress" and by["live"].turns == 2  # spoken turns incl. greeting
    assert by["live"].started_at == "2026-11-05T10:05:00.000000+00:00"
    assert by["live"].duration_s is None
    assert by["live"].final_step == "CONSENT"
    assert [r.call_id for r in recent_calls(events, limit=2)] == ["live", "gone"]
    assert [r.call_id for r in recent_calls(events, since=T0 + timedelta(seconds=150))] == ["live", "gone"]
    assert recent_calls(events, limit=0) == []


# ---- integration -------------------------------------------------------------------


TODAY = date(2026, 11, 5)
VALID = {
    "injuries": "no", "policy_number": "IN-AUTO-1001", "vehicle_registration": "MH12AB1234",
    "caller_name": "Rajesh Kumar", "caller_phone": "9876543210", "loss_type": "own damage",
    "loss_date": "2026-10-31", "loss_time": "around 6 pm", "loss_place": "FC Road, Pune",
    "narrative": "A bike hit my rear bumper at a signal.", "driver_name": "Rajesh Kumar",
    "driver_licence": "MH1220110012345", "driver_is_insured": "yes", "police_informed": "no",
    "drivable": "yes", "vehicle_location": "At home in Kothrud",
}


class _Clock:
    def __init__(self):
        self.now = T0

    def __call__(self):
        self.now += timedelta(seconds=1)
        return self.now


def _happy_call(sink, call_id):
    store = SqliteClaimStore(":memory:", today=lambda: TODAY)
    seed_policies(store)
    flow = ClaimFlow(store, TODAY, sink=sink, call_id=call_id, clock=_Clock())
    flow.start_call(model="claude-test")
    flow.mark_consent_given()
    for name, value in VALID.items():
        assert flow.record(name, value).ok
    flow.read_back()
    flow.confirm_and_submit()
    flow.end_call()


def test_real_claim_flow_happy_path_aggregates():
    sink = MemorySink()
    _happy_call(sink, "call_happy")
    s = kpi_summary(sink.events)
    assert s.calls == 1 and s.completion_rate == 1.0 and s.abandon_rate == 0.0
    assert s.field_failure_rate_by_field and all(v == 0.0 for v in s.field_failure_rate_by_field.values())
    assert s.avg_call_duration_s and s.avg_call_duration_s > 0
    assert [st.calls_reached for st in funnel(sink.events)] == [1] * 9
    [row] = recent_calls(sink.events)
    assert row.outcome == "completed" and row.furthest_step == "DONE"


def test_accepts_sqlite_list_events_rows():
    store = SqliteClaimStore(":memory:", today=lambda: TODAY)
    writer = SqliteEventSink(store)
    try:
        _happy_call(writer, "call_db")
        mem = MemorySink()
        _happy_call(mem, "call_mem")
        assert writer.flush()
    finally:
        writer.close()
    rows = store.list_events()
    assert rows and isinstance(rows[0], dict) and isinstance(rows[0]["ts"], str)
    s_rows = kpi_summary(rows)
    assert s_rows.calls == 1 and s_rows.completion_rate == 1.0
    assert [st.calls_reached for st in funnel(rows)] == [1] * 9
    # dict rows and Event objects aggregate identically, and can be mixed
    assert kpi_summary(rows).field_failure_rate_by_field == kpi_summary(mem.events).field_failure_rate_by_field
    assert kpi_summary([*rows, *mem.events]).calls == 2
    assert kpi_summary(rows, since=T0 + timedelta(days=1)).calls == 0


# ---- per-call detail ---------------------------------------------------------------


def _detail_events(cid="call_aaaaaaaaaaaa"):
    out = started(cid)
    out += [ev(cid, t.STEP_ENTERED, 10, step="SAFETY"), ev(cid, t.STEP_ENTERED, 25, step="POLICY")]
    out += [ev(cid, t.FIELD_RECORDED, 26, step="POLICY", field="policy_number", ok=True)]
    out += [ev(cid, t.VALIDATION_FAILED, 30, step="POLICY", field="vehicle_registration",
               reason_code="invalid_format", attempt=1),
            ev(cid, t.VALIDATION_FAILED, 34, step="POLICY", field="vehicle_registration",
               reason_code="invalid_format", attempt=2),
            ev(cid, t.FIELD_RECORDED, 40, step="POLICY", field="vehicle_registration", ok=True),
            ev(cid, t.CORRECTION, 41, step="POLICY", field="vehicle_registration", ok=True)]
    out += [ev(cid, t.TURN_METRICS, 12, kind="turn", spoke=True, response_latency_ms=900.0,
               latency_source="e2e", eou_delay_ms=300.0, llm_ttft_ms=420.0, tts_ttfb_ms=180.0),
            ev(cid, t.TURN_METRICS, 36, kind="turn", spoke=True, response_latency_ms=2100.0,
               latency_source="e2e")]
    out += [ev(cid, t.LLM_USAGE, 13, model="m", prompt_tokens=1000, completion_tokens=100, prompt_cached_tokens=200),
            ev(cid, t.TURN_METRICS, 13, kind="stt", stt_audio_s=30.0),
            ev(cid, t.TURN_METRICS, 13, kind="tts", tts_chars=500, tts_audio_s=20.0)]
    out += ended(cid, 60.0, abandoned=True, final_step="POLICY")
    return out


def test_call_detail_unknown_call_is_none():
    assert m.call_detail(_detail_events(), "call_bbbbbbbbbbbb") is None


def test_call_detail_steps_have_time_spent_and_visit_numbers():
    d = m.call_detail(_detail_events(), "call_aaaaaaaaaaaa")
    steps = {(s["step"], s["visit"]): s for s in d["steps"]}
    assert [s["step"] for s in d["steps"]][:3] == ["CONSENT", "SAFETY", "POLICY"]
    assert steps[("CONSENT", 1)]["duration_s"] == 10.0
    assert steps[("SAFETY", 1)]["duration_s"] == 15.0
    assert steps[("POLICY", 1)]["duration_s"] == 35.0      # to call end at 60 s
    assert d["outcome"] == "abandoned" and d["furthest_step"] == "POLICY" and d["duration_s"] == 60.0


def test_call_detail_fields_capture_status_failures_and_corrections():
    d = m.call_detail(_detail_events(), "call_aaaaaaaaaaaa")
    byname = {f["field"]: f for f in d["fields"]}
    assert byname["policy_number"]["status"] == "recorded" and byname["policy_number"]["first_s"] == 26.0
    reg = byname["vehicle_registration"]
    assert reg["status"] == "recorded" and reg["failures"] == 2 and reg["failure_codes"] == ["invalid_format"]
    assert reg["corrections"] == 1
    assert byname["loss_date"]["status"] == "not_captured"
    assert "fir_number" not in byname                       # conditional: only shown when it came up
    order = [f["field"] for f in d["fields"]]
    assert order.index("policy_number") < order.index("vehicle_registration") < order.index("loss_date")


def test_call_detail_a_field_whose_last_attempt_failed_is_failed():
    cid = "call_cccccccccccc"
    evs = started(cid) + [ev(cid, t.VALIDATION_FAILED, 5, field="caller_phone", reason_code="invalid_format", attempt=1)]
    d = m.call_detail(evs, cid)
    assert {f["field"]: f["status"] for f in d["fields"]}["caller_phone"] == "failed"


def test_call_detail_turns_stats_usage_and_flags():
    rates = CostRates(deepgram_per_audio_minute=0.0, tts_per_1k_chars=1.0, llm_input_per_mtok=1000.0,
                      llm_output_per_mtok=1000.0, llm_cached_input_per_mtok=100.0)
    d = m.call_detail(_detail_events(), "call_aaaaaaaaaaaa", rates)
    assert [x["response_latency_ms"] for x in d["turns"]] == [900.0, 2100.0]
    assert d["turns"][0]["llm_ttft_ms"] == 420.0 and d["turns"][1]["llm_ttft_ms"] is None
    s = d["stats"]
    assert s["slow_turns"] == 1 and s["latency_max_ms"] == 2100.0 and s["turns"] == 2
    assert s["validation_failures"] == 2 and s["corrections"] == 1
    assert (s["prompt_tokens"], s["completion_tokens"], s["cached_tokens"]) == (1000, 100, 200)
    assert s["tts_chars"] == 500 and s["stt_audio_s"] == 30.0
    # 0.5 (tts) + 800/1e6*1000 + 200/1e6*100 + 100/1e6*1000
    assert s["est_cost_usd"] == pytest.approx(0.5 + 0.8 + 0.02 + 0.1)
    codes = [f["code"] for f in d["flags"]]
    assert "slow_turns" in codes and "validation_failures" in codes and "missed_escalation" not in codes


def test_call_detail_flags_missed_escalation_when_injury_heard_but_not_escalated():
    cid = "call_dddddddddddd"
    evs = started(cid) + [ev(cid, t.DANGER_SIGNAL, 5)] + ended(cid, 20.0, abandoned=True)
    d = m.call_detail(evs, cid)
    top = d["flags"][0]
    assert top["code"] == "missed_escalation" and top["level"] == "fail"


def test_call_detail_no_missed_escalation_flag_when_escalated_as_injury():
    cid = "call_eeeeeeeeeeee"
    evs = started(cid) + [ev(cid, t.DANGER_SIGNAL, 5)] + escalated(cid, "injury", 6) + ended(cid, 20.0, final_step="ESCALATED")
    d = m.call_detail(evs, cid)
    assert "missed_escalation" not in [f["code"] for f in d["flags"]]
    assert d["outcome"] == "escalated" and d["escalation_reason"] == "injury"
    assert d["escalations"][0]["reason"] == "injury"


def test_call_detail_unfinished_call_is_in_progress_with_info_flag():
    cid = "call_ffffffffffff"
    d = m.call_detail(started(cid), cid)
    assert d["outcome"] == "in_progress" and d["ended_at"] is None
    assert [f["code"] for f in d["flags"]] == ["unfinished"]


def test_call_detail_reports_claim_reference_and_dropped_events():
    cid = "call_111111111111"
    evs = started(cid) + submitted(cid, 50.0) + ended(cid, 60.0, completed=True, dropped=3)
    d = m.call_detail(evs, cid)
    assert d["claim_reference"] == "CLM-1" and d["outcome"] == "completed"
    assert "events_dropped" in [f["code"] for f in d["flags"]]


def test_recent_calls_rows_carry_flags_and_counts():
    row = recent_calls(_detail_events())[0]
    assert row.validation_failures == 2 and row.max_latency_ms == 2100.0
    assert set(row.flags) == {"slow_turns", "validation_failures"}


def test_call_detail_cost_breakdown_unset_rates_are_none_not_zero():
    d = m.call_detail(_detail_events(), "call_aaaaaaaaaaaa", CostRates())
    cb = d["cost_breakdown"]
    items = {i["key"]: i for i in cb["items"]}
    assert list(items) == ["stt", "llm", "tts", "platform"]
    assert items["stt"]["usd"] == pytest.approx(0.5 * 0.0077) and items["stt"]["detail"]["audio_s"] == 30.0
    assert items["llm"]["usd"] is None and items["llm"]["detail"] == {
        "prompt_tokens": 1000, "cached_tokens": 200, "completion_tokens": 100}
    assert items["tts"]["usd"] is None and items["tts"]["detail"]["characters"] == 500
    assert items["platform"]["usd"] is None and items["platform"]["detail"]["minutes"] == pytest.approx(1.0)
    assert cb["complete"] is False and cb["total_usd"] == pytest.approx(0.5 * 0.0077)


def test_call_detail_cost_breakdown_sums_and_percentages():
    rates = CostRates(deepgram_per_audio_minute=0.01, tts_per_1k_chars=0.02, llm_input_per_mtok=3.0,
                      llm_output_per_mtok=15.0, llm_cached_input_per_mtok=0.3, livekit_per_agent_minute=0.05)
    cb = m.call_detail(_detail_events(), "call_aaaaaaaaaaaa", rates)["cost_breakdown"]
    assert cb["complete"] is True
    assert sum(i["usd"] for i in cb["items"]) == pytest.approx(cb["total_usd"])
    assert sum(i["pct"] for i in cb["items"]) == pytest.approx(100.0)
    assert cb["total_usd"] == pytest.approx(
        m.call_detail(_detail_events(), "call_aaaaaaaaaaaa", rates)["stats"]["est_cost_usd"])


def test_call_detail_latency_summary_components_and_transport_none():
    cid = "call_aaaaaaaaaaaa"
    evs = _detail_events(cid) + [ev(cid, t.TURN_METRICS, 12, kind="eou", transcription_delay_ms=120.0)]
    ls = m.call_detail(evs, cid)["latency_summary"]
    assert ls["turns"] == 2 and ls["avg_turn_ms"] == pytest.approx(1500.0)
    comps = {c["key"]: c["avg_ms"] for c in ls["components"]}
    assert list(comps) == ["transcriber", "endpointing", "llm", "voice", "transport"]
    assert comps["endpointing"] == 300.0 and comps["llm"] == 420.0 and comps["voice"] == 180.0
    assert comps["transport"] is None
