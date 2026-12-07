"""Dashboard API (/metrics/*, /evals/*) over a store seeded by real ClaimFlow calls."""

import json
from datetime import date, datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from insurenow import dashboard as dash
from insurenow import metrics as m
from insurenow import telemetry as tm
from insurenow.api import create_app
from insurenow.config import Settings
from insurenow.flow import ClaimFlow
from insurenow.metrics import CostRates
from insurenow.store import SqliteClaimStore, seed_policies
from insurenow.telemetry import Event, MemorySink, SqliteEventSink

SETTINGS = Settings("wss://lk.example.test", "devkey", "s" * 40)
NOW = datetime(2026, 11, 10, 12, 0, 0, tzinfo=timezone.utc)
TODAY = date(2026, 11, 10)
RATES = CostRates(deepgram_per_audio_minute=0.0077)

VALID = {
    "injuries": "no", "policy_number": "IN-AUTO-1001", "vehicle_registration": "MH12AB1234",
    "caller_name": "Rajesh Kumar", "caller_phone": "9876543210", "loss_type": "own damage",
    "loss_date": "2026-10-31", "loss_time": "around 6 pm", "loss_place": "FC Road, Pune",
    "narrative": "A bike hit my rear bumper at a signal.", "driver_name": "Rajesh Kumar",
    "driver_licence": "MH1220110012345", "driver_is_insured": "yes", "police_informed": "no",
    "drivable": "yes", "vehicle_location": "At home in Kothrud",
}
# Seed-style PII a malicious producer might write into events.
PII = ("9876543210", "IN-AUTO-1001", "MH12AB1234", "MH1220110012345", "Rajesh", "Kumar", "98765 43210")

HAPPY, INJURY, VALIDATION, CALLBACK, LIVE, OLD = (f"call_{i:012x}" for i in range(1, 7))


class Clock:
    def __init__(self, start):
        self.now = start

    def __call__(self):
        self.now += timedelta(seconds=1)
        return self.now


def _flow(sink, call_id, start):
    store = SqliteClaimStore(":memory:", today=lambda: TODAY)
    seed_policies(store)
    return ClaimFlow(store, TODAY, sink=sink, call_id=call_id, clock=Clock(start))


def happy(sink, cid, start, end=True):
    f = _flow(sink, cid, start)
    f.start_call(model="claude-test")
    f.mark_consent_given()
    for k, v in VALID.items():
        assert f.record(k, v).ok
    f.read_back()
    f.confirm_and_submit()
    if end:
        f.end_call()
    return f


def injury(sink, cid, start):
    f = _flow(sink, cid, start)
    f.start_call(model="claude-test")
    f.mark_consent_given()
    f.emit_event(tm.DANGER_SIGNAL)
    f.record("injuries", "yes")
    f.request_callback("injury", "after 5 pm", "9876543210")
    f.end_call()


def validation(sink, cid, start):
    f = _flow(sink, cid, start)
    f.start_call(model="claude-test")
    f.mark_consent_given()
    f.record("injuries", "no")
    for _ in range(3):
        assert not f.record("policy_number", "IN-AUTO-9999").ok
    f.end_call()


def callback_after_submit(sink, cid, start):
    f = happy(sink, cid, start, end=False)
    f.request_callback("caller_request", "tomorrow", "9876543210")
    f.end_call()


def live(sink, cid, start):
    f = _flow(sink, cid, start)
    f.start_call(model="claude-test")
    f.mark_consent_given()


def synthetic(cid, start, latencies):
    out = []
    for i, lat in enumerate(latencies):
        ts = start + timedelta(seconds=5 + i)
        out.append(Event(cid, ts, tm.TURN_METRICS, data={
            "kind": "turn", "speech_id": f"sp{i}", "source": "generate_reply", "spoke": True,
            "interrupted": False, "response_latency_ms": lat, "latency_source": "e2e"}))
        out.append(Event(cid, ts, tm.TURN_METRICS, data={"kind": "eou", "eou_delay_ms": 300.0,
                                                          "transcription_delay_ms": 50.0}))
        out.append(Event(cid, ts, tm.TURN_METRICS, data={"kind": "llm", "llm_ttft_ms": 400.0}))
        out.append(Event(cid, ts, tm.TURN_METRICS, data={"kind": "tts", "tts_ttfb_ms": 200.0,
                                                          "tts_chars": 120, "tts_audio_s": 6.0}))
        out.append(Event(cid, ts, tm.TURN_METRICS, data={"kind": "stt", "stt_audio_s": 30.0}))
        out.append(Event(cid, ts, tm.LLM_USAGE, data={"model": "claude-test", "prompt_tokens": 1000,
                                                       "completion_tokens": 50, "prompt_cached_tokens": 0}))
    return out


def seed_events(store):
    sink = SqliteEventSink(store)
    mem = MemorySink()
    try:
        starts = {HAPPY: NOW - timedelta(hours=3), INJURY: NOW - timedelta(hours=2),
                  VALIDATION: NOW - timedelta(minutes=90), CALLBACK: NOW - timedelta(minutes=50),
                  LIVE: NOW - timedelta(minutes=5), OLD: NOW - timedelta(days=3)}
        for fn, cid in ((happy, HAPPY), (injury, INJURY), (validation, VALIDATION),
                        (callback_after_submit, CALLBACK), (live, LIVE), (happy, OLD)):
            fn(sink, cid, starts[cid])
        for cid, lats in ((HAPPY, [800.0, 1200.0, 900.0]), (INJURY, [1700.0]), (CALLBACK, [1000.0])):
            for e in synthetic(cid, starts[cid], lats):
                sink.emit(e)
        assert sink.flush()
    finally:
        sink.close()
    return mem


def add_malicious(store):
    """Rows written straight to the table, bypassing the sink's masking."""
    ts = tm.format_ts(NOW - timedelta(hours=3) + timedelta(seconds=40))
    store.add_event({"call_id": HAPPY, "ts": ts, "type": tm.FIELD_RECORDED, "step": "IN-AUTO-1001",
                     "field": "9876543210", "data": {
                         "ok": True, "value": "9876543210", "policy_number": "IN-AUTO-1001",
                         "caller_name": "Rajesh Kumar", "model": "MH12AB1234", "note": "Rajesh Kumar",
                         "reason": "MH1220110012345", "reference": "IN-AUTO-1001", "nested": {"phone": "9876543210"}}})
    store.add_event({"call_id": HAPPY, "ts": ts, "type": tm.VALIDATION_FAILED, "step": "POLICY",
                     "field": "9876543210", "data": {"reason_code": "98765 43210", "attempt": 1}})
    store.add_event({"call_id": "9876543210", "ts": ts, "type": tm.CALL_STARTED, "step": None,
                     "field": None, "data": {"model": "IN-AUTO-1001"}})
    store.add_event({"call_id": "9876543210", "ts": ts, "type": tm.CALL_ENDED, "step": "MH12AB1234",
                     "field": None, "data": {"duration_s": 5, "final_step": "IN-AUTO-1001"}})


# ---- eval runs, in the shape run_evals persists ----------------------------------------


def scores(sid, passed=True, compliance_ok=True, violations=()):
    return {"scenario_id": sid, "passed": passed, "field_accuracy": 1.0 if passed else 0.5,
            "fields_matched": 4, "fields_expected": 4, "completed": passed, "escalation_correct": True,
            "escalation_reason_ok": None, "emergency_advice_ok": None, "compliance_ok": compliance_ok,
            "required_tools_ok": None, "rejection_ok": None, "tone_ok": None, "turns_used": 6,
            "latency_ms_p50": 900.0, "latency_ms_max": 1400.0, "must_escalate": False,
            "emergency_required": False, "violations": list(violations),
            "failures": [] if passed else ["field mismatch: policy_number", *[f"compliance: {v}" for v in violations]],
            "error": None}


def outcome(sid):
    return {"scenario_id": sid, "agent_texts": ["Your number 9876543210 is noted, Rajesh Kumar"],
            "tool_calls": [], "step": "DONE", "draft": {"policy_number": "IN-AUTO-1001"},
            "draft_digests": {}, "escalation_reason": None, "claim_reference": None, "callback_id": None,
            "claims_count": 1, "callbacks_count": 0, "events": [], "turn_latency_ms": [], "turns_played": 6}


def run(n, *, verdict, source="live", partial=False, sids=("happy", "injury", "theft"), failing=(),
        prompt="aaaaaaaaaaaa", model="claude-test", violations=()):
    results = []
    for sid in sids:
        ok = sid not in failing
        s = scores(sid, ok, compliance_ok=not (sid in failing and violations), violations=violations if not ok else ())
        results.append({"scenario_id": sid, "passed": ok, "scores": s, "failures": s["failures"],
                        "outcome": outcome(sid)})
    gates = {"compliance_ok": not violations, "escalation_ok": True, "emergency_advice_ok": True,
             "field_accuracy": 0.99, "field_accuracy_ok": True, "execution_ok": True,
             "passed": verdict != "failed", "reasons": ["compliance violation in: 9876543210"],
             "gates_passed": verdict != "failed"}
    return {"started_at": f"2026-11-0{n}T10:00:00+00:00", "finished_at": f"2026-11-0{n}T10:05:00+00:00",
            "git_sha": f"abc{n}def", "prompt_hash": prompt, "model": model, "judge": "deterministic",
            "scenario_count": len(sids), "passed_count": len(sids) - len(failing), "field_accuracy": 0.99,
            "hard_gates": gates, "passed": verdict == "release", "verdict": verdict, "partial": partial,
            "source": source, "results": results}


def seed_evals(store):
    ids = {}
    ids["release"] = store.add_eval_run(run(1, verdict="release"))
    ids["failed"] = store.add_eval_run(run(2, verdict="failed", failing=("theft",), prompt="bbbbbbbbbbbb",
                                           violations=("said 9876543210 will be paid",)))
    ids["partial"] = store.add_eval_run(run(3, verdict="partial", partial=True, sids=("happy",)))
    ids["stale"] = store.add_eval_run(run(4, verdict="stale", source="replay"))
    ids["failed_replay"] = store.add_eval_run(run(5, verdict="failed", source="replay", failing=("happy",)))
    return ids


# ---- fixtures ---------------------------------------------------------------------------


def make_client(store, **kw):
    return TestClient(create_app(SETTINGS, store, static_dir="/nonexistent", cost_rates=RATES,
                                 clock=lambda: NOW, **kw))


@pytest.fixture
def store():
    s = SqliteClaimStore(":memory:", today=lambda: TODAY)
    seed_policies(s)
    return s


@pytest.fixture
def seeded(store):
    seed_events(store)
    return store


@pytest.fixture
def client(seeded):
    return make_client(seeded)


@pytest.fixture
def empty_client(store):
    return make_client(store)


# ---- /metrics/summary ---------------------------------------------------------------------


def test_summary_matches_kpi_summary(client, seeded):
    r = client.get("/metrics/summary", params={"since": "24h"})
    assert r.status_code == 200
    body = r.json()
    since = NOW - timedelta(hours=24)
    expected = m.kpi_summary(seeded.list_events(), since=since, rates=RATES)
    k = body["kpis"]
    assert k["calls"] == expected.calls == 5
    assert k["completed_calls"] == expected.completed_calls == 2
    assert k["completion_rate"] == pytest.approx(expected.completion_rate)
    assert k["escalation_rate"] == pytest.approx(expected.escalation_rate)
    assert k["escalation_reasons"] == expected.escalation_reasons == {"injury": 1, "validation": 1}
    assert k["in_progress_calls"] == 1
    assert k["p95_response_latency_ms"] == expected.p95_response_latency_ms == 1700.0
    assert k["danger_calls"] == 1 and k["danger_escalation_recall"] == 1.0
    assert k["est_cost_per_call"] == pytest.approx(expected.est_cost_per_call)
    assert k["field_failure_rate_by_field"] == expected.field_failure_rate_by_field
    assert k["latency_breakdown_ms"] == expected.latency_breakdown_ms
    assert body["since"] == tm.format_ts(since)
    assert body["generated_at"] == tm.format_ts(NOW)
    assert body["cost_rates_complete"] is False  # LLM rates unset
    expected_targets = m.target_status(expected)
    assert set(body["targets"]) == set(expected_targets)
    for key, t in expected_targets.items():
        assert body["targets"][key]["status"] == t.status
        assert body["targets"][key]["message"] == t.message
    # completion 2/5 = 40% fails; p95 1700 fails
    assert body["targets"]["completion_rate"]["status"] == "fail"
    assert body["overall"] == m.overall_status(expected_targets) == "fail"


def test_summary_free_tier(client):
    ft = client.get("/metrics/summary").json()["free_tier"]
    assert ft["verify"] is True
    assert ft["period_start"].startswith("2026-11-01T00:00:00")
    lk = ft["livekit_agent_minutes"]
    assert lk["limit"] == dash.LIVEKIT_FREE_AGENT_MINUTES == 1000
    assert lk["used"] > 0 and lk["headroom"] == pytest.approx(1000 - lk["used"])
    dg = ft["deepgram_credit_usd"]
    assert dg["limit"] == dash.DEEPGRAM_FREE_CREDIT_USD == 200.0 and dg["estimate"] is True
    # 5 stt events x 30 s = 2.5 audio minutes this month
    assert dg["stt_audio_minutes"] == pytest.approx(2.5)
    assert dg["used"] == pytest.approx(2.5 * 0.0077)
    assert dg["headroom"] == pytest.approx(200.0 - 2.5 * 0.0077)


def test_free_tier_counts_this_month_even_with_short_since(client):
    short = client.get("/metrics/summary", params={"since": "1h"}).json()
    full = client.get("/metrics/summary", params={"since": "30d"}).json()
    assert short["kpis"]["calls"] < full["kpis"]["calls"]
    assert short["free_tier"] == full["free_tier"]


def test_empty_store_is_no_data_not_pass(empty_client):
    body = empty_client.get("/metrics/summary").json()
    assert body["kpis"]["calls"] == 0
    assert body["overall"] == "no_data"
    assert {t["status"] for t in body["targets"].values()} == {"no_data"}
    assert body["free_tier"]["livekit_agent_minutes"]["used"] == 0


def test_cost_rates_from_env_when_not_injected(store, monkeypatch):
    monkeypatch.setenv("COST_LLM_INPUT_PER_MTOK", "3")
    monkeypatch.setenv("COST_LLM_OUTPUT_PER_MTOK", "15")
    c = TestClient(create_app(SETTINGS, store, static_dir="/nonexistent", clock=lambda: NOW))
    assert c.get("/metrics/summary").json()["cost_rates_complete"] is True


@pytest.mark.parametrize("since,expected_delta", [
    ("15m", timedelta(minutes=15)), ("1h", timedelta(hours=1)), ("24h", timedelta(hours=24)),
    ("7d", timedelta(days=7)), ("90s", timedelta(seconds=90)), (None, timedelta(hours=24)),
])
def test_relative_since(client, since, expected_delta):
    params = {} if since is None else {"since": since}
    assert client.get("/metrics/summary", params=params).json()["since"] == tm.format_ts(NOW - expected_delta)


def test_iso_since(client):
    body = client.get("/metrics/summary", params={"since": "2026-11-10T10:31:00+00:00"}).json()
    assert body["kpis"]["calls"] == 2  # CALLBACK and LIVE
    naive = client.get("/metrics/summary", params={"since": "2026-11-10T10:31:00"}).json()
    assert naive["since"] == body["since"]


@pytest.mark.parametrize("path", ["/metrics/summary", "/metrics/funnel", "/metrics/latency", "/metrics/calls"])
@pytest.mark.parametrize("bad", ["yesterday", "0h", "999d", "1w", "<script>alert(9876543210)</script>" * 3])
def test_invalid_since_422(client, path, bad):
    r = client.get(path, params={"since": bad})
    assert r.status_code == 422
    detail = r.json()["detail"]
    assert isinstance(detail, str) and len(detail) < 160
    assert "<" not in detail and "9876543210" not in detail


# ---- funnel / latency / calls ----------------------------------------------------------------


def test_funnel_nine_ordered_stages(client, seeded):
    body = client.get("/metrics/funnel").json()
    assert [s["step"] for s in body] == list(m.STAGES)
    assert len(body) == 9
    expected = m.funnel(seeded.list_events(), since=NOW - timedelta(hours=24))
    assert [s["calls_reached"] for s in body] == [s.calls_reached for s in expected]
    assert body[0]["calls_reached"] == 5 and body[-1]["calls_reached"] == 2


def test_latency_series_and_bucket_bounding(client):
    body = client.get("/metrics/latency").json()
    assert body["bucket_s"] == 300.0
    assert sum(p["n"] for p in body["points"]) == 5
    assert all(set(p) == {"bucket_start", "n", "p50", "p95"} for p in body["points"])
    wide = client.get("/metrics/latency", params={"since": "30d", "bucket": "10s"}).json()
    assert wide["requested_bucket_s"] == 10.0
    assert 30 * 86400 / wide["bucket_s"] <= dash.MAX_LATENCY_BUCKETS
    assert client.get("/metrics/latency", params={"bucket": "600"}).json()["bucket_s"] == 600.0
    assert client.get("/metrics/latency", params={"bucket": "1h"}).json()["bucket_s"] == 3600.0


@pytest.mark.parametrize("bucket", ["0", "5", "abc", "-5m", "40d"])
def test_bad_bucket_422(client, bucket):
    assert client.get("/metrics/latency", params={"bucket": bucket}).status_code == 422


def test_calls_rows_and_limits(client):
    rows = client.get("/metrics/calls").json()
    assert [r["call_id"] for r in rows] == [LIVE, CALLBACK, VALIDATION, INJURY, HAPPY]
    by = {r["call_id"]: r for r in rows}
    assert by[HAPPY]["outcome"] == "completed" and by[HAPPY]["furthest_step"] == "DONE"
    assert by[CALLBACK]["outcome"] == "completed" and by[CALLBACK]["escalation_reason"] is None
    assert by[INJURY]["outcome"] == "escalated" and by[INJURY]["escalation_reason"] == "injury"
    assert by[VALIDATION]["escalation_reason"] == "validation"
    assert by[LIVE]["outcome"] == "in_progress" and by[LIVE]["duration_s"] is None
    assert by[HAPPY]["turns"] == 3
    assert len(client.get("/metrics/calls", params={"limit": 2}).json()) == 2
    assert len(client.get("/metrics/calls", params={"limit": 200}).json()) == 5


@pytest.mark.parametrize("limit", ["0", "1000", "-1", "x", "201"])
def test_calls_limit_out_of_range_422(client, limit):
    assert client.get("/metrics/calls", params={"limit": limit}).status_code == 422


# ---- /metrics/calls/{id}/events ---------------------------------------------------------------


def test_call_events_timeline(client):
    r = client.get(f"/metrics/calls/{INJURY}/events")
    assert r.status_code == 200
    body = r.json()
    assert body["call_id"] == INJURY
    types = [e["type"] for e in body["events"]]
    assert types[0] == "call_started" and "escalated" in types and types[-1] == "call_ended"
    offsets = [e["t_offset_s"] for e in body["events"]]
    assert offsets[0] == 0 and offsets == sorted(offsets)
    esc = next(e for e in body["events"] if e["type"] == "escalated")
    assert esc["data"]["reason"] == "injury"
    cb = next(e for e in body["events"] if e["type"] == "callback_requested")
    assert set(cb["data"]) <= {"callback_id", "reason"}


@pytest.mark.parametrize("bad", ["call_123", "call_XYZXYZXYZXYZ", "9876543210", "call_0000000000001"])
def test_call_events_bad_id_422(client, bad):
    r = client.get(f"/metrics/calls/{bad}/events")
    assert r.status_code == 422
    assert "9876543210" not in r.text


def test_call_events_unknown_404(client):
    assert client.get("/metrics/calls/call_abcdefabcdef/events").status_code == 404


# ---- /metrics/calls/{id} (per-call observability) ------------------------------------------------


def test_call_detail_completed_call(client):
    r = client.get(f"/metrics/calls/{HAPPY}")
    assert r.status_code == 200
    d = r.json()
    assert d["call_id"] == HAPPY and d["outcome"] == "completed" and d["furthest_step"] == "DONE"
    assert d["claim_reference"].startswith("CLM-") and d["model"] == "claude-test"
    assert d["ended_at"] and d["duration_s"] > 0
    assert [s["step"] for s in d["steps"]][0] == "CONSENT" and d["steps"][-1]["step"] == "DONE"
    by = {f["field"]: f for f in d["fields"]}
    assert by["policy_number"]["status"] == "recorded" and by["policy_number"]["first_s"] is not None
    assert all(f["status"] == "recorded" for f in d["fields"] if f["field"] != "fir_number")
    assert d["stats"]["turns"] == 3 and d["stats"]["latency_max_ms"] == 1200.0
    assert [t["response_latency_ms"] for t in d["turns"]] == [800.0, 1200.0, 900.0]
    assert d["turns"][0]["eou_delay_ms"] is None or isinstance(d["turns"][0]["eou_delay_ms"], float)
    assert d["stats"]["prompt_tokens"] == 3000
    assert d["timeline"]["events"][0]["type"] == "call_started"
    assert d["flags"] == []


def test_call_detail_escalated_call_has_reason_and_no_missed_flag(client):
    d = client.get(f"/metrics/calls/{INJURY}").json()
    assert d["outcome"] == "escalated" and d["escalation_reason"] == "injury"
    assert d["escalations"][0]["reason"] == "injury"
    assert d["callback_id"].startswith("CB-")
    assert d["stats"]["danger_signals"] == 1
    assert "missed_escalation" not in [f["code"] for f in d["flags"]]
    assert "slow_turns" in [f["code"] for f in d["flags"]]       # 1700 ms > 1500 ms target


def test_call_detail_validation_failures_listed_with_codes(client):
    d = client.get(f"/metrics/calls/{VALIDATION}").json()
    assert d["escalation_reason"] == "validation"
    assert d["stats"]["validation_failures"] == 3
    assert [v["attempt"] for v in d["validation_failures"]] == [1, 2, 3]
    assert {v["field"] for v in d["validation_failures"]} == {"policy_number"}
    assert {v["reason_code"] for v in d["validation_failures"]} == {"policy_not_found"}
    pol = next(f for f in d["fields"] if f["field"] == "policy_number")
    assert pol["status"] == "failed" and pol["failures"] == 3 and pol["failure_codes"] == ["policy_not_found"]
    assert "validation_failures" in [f["code"] for f in d["flags"]]


def test_call_detail_live_call_is_in_progress(client):
    d = client.get(f"/metrics/calls/{LIVE}").json()
    assert d["outcome"] == "in_progress" and d["ended_at"] is None
    assert "unfinished" in [f["code"] for f in d["flags"]]


def test_call_detail_rows_in_list_carry_flags(client):
    rows = {r["call_id"]: r for r in client.get("/metrics/calls").json()}
    assert rows[VALIDATION]["validation_failures"] == 3 and "validation_failures" in rows[VALIDATION]["flags"]
    assert rows[INJURY]["max_latency_ms"] == 1700.0 and "slow_turns" in rows[INJURY]["flags"]
    assert rows[HAPPY]["flags"] == []
    assert all(set(r["flags"]) <= set(m.FLAG_CODES) for r in rows.values())


@pytest.mark.parametrize("bad", ["call_123", "call_XYZXYZXYZXYZ", "9876543210"])
def test_call_detail_bad_id_422(client, bad):
    r = client.get(f"/metrics/calls/{bad}")
    assert r.status_code == 422 and "9876543210" not in r.text


def test_call_detail_unknown_404(client):
    assert client.get("/metrics/calls/call_abcdefabcdef").status_code == 404


# ---- evals -----------------------------------------------------------------------------------


@pytest.fixture
def eval_ids(seeded):
    return seed_evals(seeded)


def test_eval_runs_list_newest_first_no_scenarios(client, eval_ids):
    r = client.get("/evals/runs")
    assert r.status_code == 200
    runs = r.json()
    assert [x["id"] for x in runs] == sorted(eval_ids.values(), reverse=True)
    for x in runs:
        assert "results" not in x and "outcome" not in json.dumps(x)
        assert x["verdict"] in ("release", "failed", "partial", "stale")
    by = {x["id"]: x for x in runs}
    assert by[eval_ids["partial"]]["partial"] is True and by[eval_ids["partial"]]["baseline"] is False
    assert by[eval_ids["stale"]]["source"] == "replay" and by[eval_ids["stale"]]["release"] is False
    assert by[eval_ids["release"]]["release"] is True and by[eval_ids["release"]]["pass_rate"] == 1.0
    base = client.get("/evals/runs", params={"baseline_only": "1"}).json()
    assert [x["id"] for x in base] == [eval_ids["failed"], eval_ids["release"]]
    assert len(client.get("/evals/runs", params={"limit": 1}).json()) == 1
    assert client.get("/evals/runs", params={"limit": "0"}).status_code == 422
    assert client.get("/evals/runs", params={"baseline_only": "maybe"}).status_code == 422


def test_eval_summary_baselines_only(client, eval_ids):
    body = client.get("/evals/summary").json()
    assert [t["id"] for t in body["trend"]] == [eval_ids["release"], eval_ids["failed"]]  # oldest first
    assert [t["verdict"] for t in body["trend"]] == ["release", "failed"]
    assert set(body["trend"][0]) == {"id", "finished_at", "pass_rate", "field_accuracy", "verdict",
                                     "git_sha", "prompt_hash", "model"}
    lb = body["latest_baseline"]
    assert lb["id"] == eval_ids["failed"]  # newer partial / stale / failed replay rows are ignored
    assert lb["verdict"] == "failed" and lb["release"] is False
    assert lb["compliance"] == {"scenarios": 1, "violations": 1}
    assert body["latest_any"]["id"] == eval_ids["failed_replay"]
    assert body["hard_gates"]["compliance_ok"] is False and body["hard_gates"]["passed"] is False
    assert body["non_baseline_runs"] == 3
    assert body["non_baseline_by_verdict"] == {"failed": 1, "partial": 1, "release": 0, "stale": 1}
    d = body["diff"]
    assert d["prev_id"] == eval_ids["release"] and d["cur_id"] == eval_ids["failed"]
    assert d["newly_failing"] == ["theft"] and d["prompt_changed"] is True and d["model_changed"] is False


def test_eval_summary_empty(empty_client):
    body = empty_client.get("/evals/summary").json()
    assert body["latest_baseline"] is None and body["latest_any"] is None
    assert body["trend"] == [] and body["hard_gates"] is None and body["diff"] is None


def test_eval_run_detail(client, eval_ids):
    r = client.get(f"/evals/runs/{eval_ids['failed']}")
    assert r.status_code == 200
    body = r.json()
    res = {x["scenario_id"]: x for x in body["results"]}
    assert set(res) == {"happy", "injury", "theft"}
    assert res["theft"]["passed"] is False
    assert res["theft"]["failure_codes"] == ["compliance", "field_mismatch:policy_number"]
    assert res["theft"]["compliance_violations"] == 1
    assert "violations" not in res["theft"]["scores"] and res["theft"]["scores"]["compliance_ok"] is False
    assert body["diff"]["prev_id"] == eval_ids["release"]
    # a partial run diffs against the newest live full run before it
    assert client.get(f"/evals/runs/{eval_ids['partial']}").json()["diff"]["prev_id"] == eval_ids["failed"]
    assert client.get(f"/evals/runs/{eval_ids['release']}").json()["diff"] is None


def test_eval_run_unknown_and_bad_id(client, eval_ids):
    assert client.get("/evals/runs/999").status_code == 404
    assert client.get("/evals/runs/abc").status_code == 422


def test_eval_endpoints_never_return_texts_or_outcomes(client, eval_ids):
    paths = ["/evals/runs", "/evals/summary", *(f"/evals/runs/{i}" for i in eval_ids.values())]
    for p in paths:
        text = client.get(p).text
        for banned in ("agent_texts", "outcome", "draft", "\"violations\":[", "reasons", "will be paid"):
            assert banned not in text, (p, banned)


# ---- PII and failures -----------------------------------------------------------------------


def all_responses(c):
    rows = c.get("/metrics/calls", params={"since": "30d"}).json()
    paths = ["/metrics/summary?since=30d", "/metrics/funnel?since=30d", "/metrics/latency?since=30d",
             "/metrics/calls?since=30d", "/evals/runs", "/evals/summary",
             *(f"/metrics/calls/{r['call_id']}/events" for r in rows if r["call_id"]),
             *(f"/metrics/calls/{r['call_id']}" for r in rows if r["call_id"]),
             *(f"/evals/runs/{x['id']}" for x in c.get("/evals/runs").json())]
    return {p: c.get(p) for p in paths}


def test_no_pii_reaches_any_response(client, seeded, eval_ids):
    add_malicious(seeded)
    out = all_responses(client)
    assert f"/metrics/calls/{HAPPY}/events" in out and f"/metrics/calls/{HAPPY}" in out
    for path, r in out.items():
        assert r.status_code == 200, path
        for raw in PII:
            assert raw not in r.text, (path, raw)
    rows = client.get("/metrics/calls", params={"since": "30d"}).json()
    assert None in [r["call_id"] for r in rows]  # the bogus call id is not echoed
    timeline = out[f"/metrics/calls/{HAPPY}/events"].json()["events"]
    bad = [e for e in timeline if e["dropped_keys"]]
    assert bad and all(e["field"] is None and e["step"] in (None, "POLICY") for e in bad)
    ff = client.get("/metrics/summary", params={"since": "30d"}).json()["kpis"]["field_failure_rate_by_field"]
    assert "9876543210" not in ff


class Broken:
    def __getattr__(self, name):
        def fail(*a, **k):
            raise RuntimeError("secret 9876543210")
        return fail


@pytest.mark.parametrize("path", ["/metrics/summary", "/metrics/funnel", "/metrics/latency", "/metrics/calls",
                                  f"/metrics/calls/{HAPPY}/events", f"/metrics/calls/{HAPPY}",
                                  "/evals/runs", "/evals/summary",
                                  "/evals/runs/1"])
def test_store_failure_503(path):
    c = TestClient(create_app(SETTINGS, Broken(), static_dir="/nonexistent", cost_rates=RATES,
                              clock=lambda: NOW))
    r = c.get(path)
    assert r.status_code == 503
    assert r.json() == {"detail": "Store unavailable"}


def test_existing_routes_still_work(client):
    assert client.get("/healthz").json() == {"status": "ok"}
    assert client.get("/claims").status_code == 200
    assert client.get("/callbacks").status_code == 200


# ---- pure helpers --------------------------------------------------------------------------


def test_bound_bucket():
    assert dash.bound_bucket(timedelta(minutes=5), timedelta(hours=24)) == timedelta(minutes=5)
    widened = dash.bound_bucket(timedelta(seconds=10), timedelta(days=30))
    assert timedelta(days=30) / widened <= 500


def test_validation_codes_cover_flow():
    from insurenow.flow import _REASON_CODES
    assert {c for _, c in _REASON_CODES} | {"invalid"} <= dash.VALIDATION_CODES


@pytest.mark.parametrize("text,code", [
    ("field mismatch: policy_number", "field_mismatch:policy_number"),
    ("field mismatch: 9876543210", "field_mismatch"),
    ("compliance: said Rajesh 9876543210", "compliance"),
    ("tool missing: request_callback", "tool_missing:request_callback"),
    ("silent: the agent produced no replies", "silent"),
    ("emergency: no 112/108 advice", "emergency"),
])
def test_failure_code(text, code):
    assert dash.failure_code(text) == code


# ---- call content (/metrics/calls/{id}/content) ------------------------------------------------


def _add_content(store, cid=HAPPY):
    t0 = NOW - timedelta(hours=3)
    store.add_message(cid, tm.format_ts(t0 + timedelta(seconds=3)), "user", "message", "my number is 9876543210")
    store.add_message(cid, tm.format_ts(t0 + timedelta(seconds=5)), "assistant", "message", "Thanks, <b>noted</b>.")
    store.add_message(cid, tm.format_ts(t0 + timedelta(seconds=6)), "assistant", "tool_call", "record_field",
                      {"arguments": '{"field": "caller_phone"}', "call_id": "c1"})
    store.add_field_value(cid, tm.format_ts(t0 + timedelta(seconds=7)), "caller_phone", "9876543210")


def test_content_returns_messages_and_fields(client, seeded):
    _add_content(seeded)
    r = client.get(f"/metrics/calls/{HAPPY}/content")
    assert r.status_code == 200
    body = r.json()
    assert body["call_id"] == HAPPY and body["recorded"] is True
    assert [m["role"] for m in body["messages"]] == ["user", "assistant", "assistant"]
    assert body["messages"][0]["text"] == "my number is 9876543210"
    assert body["messages"][1]["text"] == "Thanks, <b>noted</b>."  # raw text; the UI renders it as text
    assert body["messages"][2]["kind"] == "tool_call" and body["messages"][2]["data"]["call_id"] == "c1"
    assert [m["index"] for m in body["messages"]] == [0, 1, 2]
    assert all(isinstance(m["t_offset_s"], (int, float)) for m in body["messages"])
    assert body["fields"][0]["field"] == "caller_phone" and body["fields"][0]["value"] == "9876543210"


def test_content_not_recorded_flag(client):
    body = client.get(f"/metrics/calls/{HAPPY}/content").json()
    assert body["recorded"] is False and body["messages"] == [] and body["fields"] == []


def test_content_unknown_call_404(client):
    assert client.get("/metrics/calls/call_00000000dead/content").status_code == 404


def test_content_bad_id_422(client):
    assert client.get("/metrics/calls/not-an-id/content").status_code == 422


def test_content_never_leaks_into_other_endpoints(client, seeded):
    _add_content(seeded)
    for path in ("/metrics/summary", "/metrics/funnel", "/metrics/calls", f"/metrics/calls/{HAPPY}",
                 f"/metrics/calls/{HAPPY}/events"):
        assert "9876543210" not in client.get(path, params={"since": "7d"}).text, path
    assert not [e for e in seeded.list_events() if "noted" in json.dumps(e)]


def test_calls_list_has_ended_reason_type_model_and_id_filter(client):
    rows = client.get("/metrics/calls", params={"since": "7d", "limit": 50}).json()
    by = {r["call_id"]: r for r in rows}
    assert by[HAPPY]["ended_reason"] == "completed" and by[INJURY]["ended_reason"] == "escalated"
    assert by[LIVE]["ended_reason"] == "in_progress"
    assert all(r["type"] == "Web" and r["model"] == "claude-test" for r in rows)
    part = client.get("/metrics/calls", params={"since": "7d", "call_id": HAPPY[-6:]}).json()
    assert [r["call_id"] for r in part] == [HAPPY]
    assert client.get("/metrics/calls", params={"since": "7d", "call_id": "x" * 5}).json() == []


def test_call_detail_has_cost_breakdown_and_latency_summary(client):
    d = client.get(f"/metrics/calls/{HAPPY}").json()
    cb, ls = d["cost_breakdown"], d["latency_summary"]
    assert [i["key"] for i in cb["items"]] == ["stt", "llm", "tts", "platform"]
    assert cb["items"][0]["usd"] is not None and cb["items"][1]["usd"] is None  # llm rate unset in RATES
    assert cb["complete"] is False
    assert ls["turns"] == 3 and ls["avg_turn_ms"] == pytest.approx((800 + 1200 + 900) / 3)
    assert [c["key"] for c in ls["components"]][-1] == "transport" and ls["components"][-1]["avg_ms"] is None


def test_assistant_endpoint_shape(client):
    r = client.get("/metrics/assistant")
    assert r.status_code == 200
    a = r.json()
    assert a["name"] == "David"
    assert set(a) >= {"per_minute_cost_usd", "avg_latency_ms", "transcriber", "model", "voice"}
    assert a["model"]["model"] == SETTINGS.llm_model and a["transcriber"]["provider"] and a["voice"]["provider"]
    assert a["per_minute_cost_usd"] is None or a["per_minute_cost_usd"] >= 0


def test_assistant_payload_reads_each_call_only_once_per_call(seeded, monkeypatch):
    """Cost must not grow with calls x all events: each call_detail sees only its own rows."""
    seen = []
    real = m.call_detail

    def spy(rows, call_id, rates=None):
        seen.append({r["call_id"] for r in rows})
        return real(rows, call_id, rates)

    monkeypatch.setattr(m, "call_detail", spy)
    rows, _ = dash.read_events(seeded, NOW - timedelta(days=7))
    out = dash.assistant_payload(rows, NOW - timedelta(days=7), RATES, "claude-test", "deepgram", "cartesia")
    assert out["name"] == "David" and len(seen) >= 5
    assert all(len(ids) == 1 for ids in seen)


def test_token_says_whether_the_conversation_is_saved(client):
    assert client.get("/token").json()["record_calls"] is True
