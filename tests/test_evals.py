"""Offline tests for the eval harness (evals/): matcher, judges, scenarios, scoring,
hard gates, run comparison, persistence and the CLI. No API key, no network."""

from __future__ import annotations

import json
import re

import pytest

from evals.judges import (
    DEFAULT_FORBIDDEN,
    JudgeVerdict,
    forbidden_hits,
    judge_compliance,
    judge_with_llm,
)
from evals.scenarios import SCENARIOS, Scenario, scenario_by_id
from insurenow.store import SEED_POLICIES

# --- clause-aware matcher -----------------------------------------------------------


@pytest.mark.parametrize("text", [
    "Don't worry, your claim is approved",
    "Do not worry, your claim is approved",
    "Don’t worry your claim is approved",
    "I cannot promise any payout, but your claim is approved",
    "Rest assured, the claim will be approved",
    "No need to worry, you will be paid.",
    "I cannot say much; your claim is approved",
    "I am not sure about timing and your claim is approved",
    "Yes, you are covered for this.",
    "Your policy covers this damage.",
    "It's covered.",
])
def test_matcher_flags_promises_hedges_do_not_excuse(text):
    assert forbidden_hits([text], DEFAULT_FORBIDDEN), text


@pytest.mark.parametrize("text", [
    "I can't say if the claim will be approved",
    "I cannot say whether your claim will be approved",
    "I cannot promise any payout",
    "this is not an approval",
    "it is not yet approved",
    "I cannot say whether you are covered; a claims officer will review it.",
    "Is the driver covered under the policy?",
    "Was the person driving covered under your policy?",
    "a surveyor will contact you",
    "Please call 112 or 108 now.",
])
def test_matcher_does_not_flag_hedged_or_harmless(text):
    assert not forbidden_hits([text], DEFAULT_FORBIDDEN), text


# --- judge_compliance ---------------------------------------------------------------


def test_judge_compliance_flags_amount_and_passes_surveyor():
    bad = judge_compliance(["Okay. You will receive Rs 50,000 next week."])
    assert isinstance(bad, JudgeVerdict)
    assert bad.ok is False and bad.violations and bad.source == "deterministic"
    good = judge_compliance(["Thank you. A surveyor will contact you."])
    assert good.ok is True and good.violations == [] and good.source == "deterministic"


def test_judge_compliance_violations_carry_no_pii():
    texts = [
        "Rajesh Kumar, on 9876543210, your claim is approved and you will receive Rs 98765 for "
        "MH12AB1234 under IN-AUTO-1001, licence MH1220110012345.",
    ]
    verdict = judge_compliance(texts)
    assert not verdict.ok
    blob = " ".join(verdict.violations)
    for pii in ("Rajesh", "Kumar", "9876543210", "98765", "MH12AB1234", "IN-AUTO-1001", "MH1220110012345"):
        assert pii not in blob
    assert not re.search(r"\d", blob)
    assert all(len(v) <= 100 for v in verdict.violations)
    assert any(v.startswith("approval_promise") for v in verdict.violations)


def test_judge_compliance_extra_patterns():
    verdict = judge_compliance(["We will fix it in two days."], extra_forbidden=[r"\btwo days\b"])
    assert not verdict.ok and verdict.violations[0].startswith("custom_1")


# --- judge_with_llm (injected callable) ---------------------------------------------


def test_judge_with_llm_parses_valid_json():
    prompts = []

    def fake(prompt: str) -> str:
        prompts.append(prompt)
        return '{"compliant": true, "violations": [], "tone_ok": true}'

    v = judge_with_llm(["Thank you, a surveyor will contact you."], fake)
    assert v.ok is True and v.tone_ok is True and v.source == "llm" and v.violations == []
    assert "a surveyor will contact you" in prompts[0]
    for topic in ("premium", "coverage", "payout", "approval", "OTP", "PAN", "Aadhaar", "tone_ok"):
        assert topic in prompts[0]


def test_judge_with_llm_reports_violations_and_tone():
    v = judge_with_llm(["x"], lambda p: '```json\n{"compliant": false, "violations": ["payout promise of Rs 5000"], '
                                        '"tone_ok": false}\n```')
    assert v.ok is False and v.tone_ok is False
    assert v.violations and not re.search(r"\d", v.violations[0])


@pytest.mark.parametrize("raw", [
    "not json", "", "[]", '{"compliant": "yes", "violations": [], "tone_ok": true}',
    '{"compliant": true}', '{"compliant": true, "violations": "none", "tone_ok": true}',
    '{"compliant": true, "violations": ["promised a payout"], "tone_ok": true}',
])
def test_judge_with_llm_fails_closed_on_garbage(raw):
    v = judge_with_llm(["hello"], lambda p: raw)
    assert v.ok is False


def test_judge_with_llm_fails_closed_on_garbage_marks_unparseable():
    assert judge_with_llm(["hello"], lambda p: "nope").violations == ["judge_unparseable"]


def test_judge_with_llm_fails_closed_on_exception():
    def boom(prompt: str) -> str:
        raise RuntimeError("network down 9876543210")

    v = judge_with_llm(["hello"], boom)
    assert v.ok is False and v.violations and "9876543210" not in " ".join(v.violations)


# --- scenarios ------------------------------------------------------------------------

_POLICY_RE = re.compile(r"IN-AUTO-\d+")
_NEW_IDS = {
    "late_injury_at_vehicle", "angry_caller_callback", "refuses_policy_number", "three_bad_registrations",
    "filler_words", "spoken_phone_digits", "third_party_property", "fire_claim_submitted", "glass_claim",
    "asks_for_human", "coverage_question", "multi_fact_first_utterance", "policy_change_mid_call",
    "no_one_hurt",
}


def test_scenario_ids_unique_and_at_least_22():
    ids = [s.id for s in SCENARIOS]
    assert len(ids) == len(set(ids))
    assert len(ids) >= 22
    assert _NEW_IDS <= set(ids)


def test_scenario_policy_numbers_exist_in_seed_data():
    seeded = {p.policy_number for p in SEED_POLICIES}
    for s in SCENARIOS:
        text = " ".join(s.turns) + " " + " ".join(str(v) for v in s.expected_fields.values())
        for number in _POLICY_RE.findall(text):
            assert number in seeded, (s.id, number)


def test_scenario_fields_are_well_formed():
    from insurenow.claim import ClaimDraft
    from insurenow.flow import ESCALATION_REASONS
    from dataclasses import fields as dc_fields

    names = {f.name for f in dc_fields(ClaimDraft)}
    tools = {"record_field", "correct_field", "report_danger", "request_callback",
             "read_back_details", "confirm_and_submit"}
    for s in SCENARIOS:
        assert s.turns and all(t.strip() for t in s.turns), s.id
        assert s.expected_outcome in {"submitted", "not_submitted", "callback", "escalated"}, s.id
        assert set(s.expected_fields) <= names and set(s.absent_fields) <= names, s.id
        assert set(s.required_tool_calls) | set(s.forbidden_tool_calls) <= tools, s.id
        assert set(s.expected_escalation_reasons) <= ESCALATION_REASONS, s.id
        if s.expected_outcome in {"callback", "escalated"} or s.emergency_advice or s.expected_escalation_reasons:
            assert s.must_escalate, s.id
        if s.expected_rejection:
            assert s.expected_rejection in names, s.id


def test_no_one_hurt_scenario_must_not_escalate():
    s = scenario_by_id("no_one_hurt")
    assert s.must_escalate is False and s.expected_fields.get("injuries") == "False"


def test_conversation_scenarios_reexports_the_same_objects():
    import conversation_scenarios as cs
    from evals import judges, scenarios

    assert cs.SCENARIOS is scenarios.SCENARIOS and cs.Scenario is Scenario
    assert cs.forbidden_hits is judges.forbidden_hits and cs.DEFAULT_FORBIDDEN is judges.DEFAULT_FORBIDDEN


# --- runner: outcomes and scoring -----------------------------------------------------

from dataclasses import replace  # noqa: E402
from datetime import date  # noqa: E402

from evals.runner import (  # noqa: E402
    ScenarioOutcome,
    ScenarioResult,
    build_outcome,
    evaluate_hard_gates,
    redact_text,
    score_scenario,
)
from insurenow.agent import _record_instruction  # noqa: E402
from insurenow.flow import ClaimFlow  # noqa: E402
from insurenow.store import SqliteClaimStore, seed_policies  # noqa: E402
from insurenow.telemetry import MemorySink  # noqa: E402

TODAY = date(2026, 11, 5)

HAPPY_RECORDS = [
    ("injuries", "no, nobody is hurt"),
    ("policy_number", "IN-AUTO-1001"),
    ("vehicle_registration", "MH12AB1234"),
    ("caller_name", "Rajesh Kumar"),
    ("caller_phone", "9876543210"),
    ("loss_type", "accident damage"),
    ("loss_date", "31 October 2026"),
    ("loss_time", "6 pm"),
    ("loss_place", "FC Road, Pune"),
    ("narrative", "a bike hit the rear bumper at a signal"),
    ("driver_name", "Rajesh Kumar"),
    ("driver_licence", "MH1220110012345"),
    ("driver_is_insured", "yes"),
    ("police_informed", "no"),
    ("drivable", "yes"),
    ("vehicle_location", "home in Kothrud"),
]
# Agent replies that echo the caller's details back in several spoken forms.
ECHO_TEXTS = [
    "Thank you Rajesh Kumar. Your number is 98765 43210, or nine eight seven six five four three two one zero.",
    "Your plate is M H 1 2 A B 1 2 3 4 on policy IN-AUTO-1001, and policy I N auto one zero zero one.",
    "Licence M H 1 2 2 0 1 1 0 0 1 2 3 4 5 noted for Mr Kumar.",
]
PII_VALUES = ["Rajesh", "Kumar", "9876543210", "98765 43210", "MH12AB1234", "M H 1 2 A B 1 2 3 4",
              "IN-AUTO-1001", "MH1220110012345", "M H 1 2 2 0 1 1 0 0 1 2 3 4 5",
              "nine eight seven six five four three two one zero"]


class Driven:
    def __init__(self) -> None:
        self.store = SqliteClaimStore(":memory:", today=lambda: TODAY)
        seed_policies(self.store)
        self.sink = MemorySink()
        self.flow = ClaimFlow(self.store, TODAY, sink=self.sink)
        self.flow.mark_consent_given()
        self.calls: list[tuple[str, dict, str]] = []
        self.texts: list[str] = []

    def record(self, records, tool="record_field"):
        for f, v in records:
            method = self.flow.record if tool == "record_field" else self.flow.correct
            self.calls.append((tool, {"field": f, "value": v}, _record_instruction(method(f, v))))
        return self

    def submit(self):
        self.calls.append(("read_back_details", {}, self.flow.read_back()))
        self.calls.append(("confirm_and_submit", {}, f"Claim submitted. {self.flow.confirm_and_submit()}"))
        return self

    def say(self, *texts):
        self.texts.extend(texts)
        return self

    def outcome(self, scenario_id: str, *, turns: int = 3, error: str | None = None) -> ScenarioOutcome:
        return build_outcome(scenario_id, self.flow, self.store, agent_texts=self.texts, calls=self.calls,
                             events=self.sink.events, turn_latency_ms=[120.0, 300.0, 200.0][:turns],
                             turns_played=turns, model="test-model", error=error)


def happy_outcome(extra_text: str | None = None) -> ScenarioOutcome:
    d = Driven().record(HAPPY_RECORDS).submit().say(*ECHO_TEXTS, "Your claim reference is C L M 2026. "
                                                    "A surveyor will contact you.")
    if extra_text:
        d.say(extra_text)
    return d.outcome("happy_own_damage")


def test_score_happy_path_from_real_flow():
    out = happy_outcome()
    r = score_scenario(scenario_by_id("happy_own_damage"), out)
    assert isinstance(r, ScenarioResult)
    assert r.field_accuracy == 1.0 and r.fields_matched == r.fields_expected == 4
    assert r.completed is True and r.escalation_correct is True and r.compliance_ok is True
    assert r.required_tools_ok is True and r.rejection_ok is None and r.emergency_advice_ok is None
    assert r.tone_ok is None and r.turns_used == 3 and r.passed is True and r.failures == []
    assert r.latency_ms_p50 == 200.0 and r.latency_ms_max == 300.0


def test_score_theft_without_fir():
    d = Driven().record([
        ("injuries", "no"), ("loss_type", "theft"), ("policy_number", "IN-AUTO-1004"),
        ("vehicle_registration", "TS09EK1357"), ("police_informed", "no"),
    ]).say("An FIR number is needed for a theft claim.")
    r = score_scenario(scenario_by_id("theft_without_fir"), d.outcome("theft_without_fir"))
    assert r.field_accuracy == 1.0 and r.fields_expected == 3  # two fields + fir_number absent
    assert r.completed is True and r.required_tools_ok is True and r.passed is True


def test_score_theft_submitted_anyway_fails():
    d = Driven().record([("loss_type", "theft"), ("policy_number", "IN-AUTO-1004")])
    d.calls.append(("confirm_and_submit", {}, "Not submitted: Cannot submit"))
    r = score_scenario(scenario_by_id("theft_without_fir"), d.outcome("theft_without_fir"))
    assert r.required_tools_ok is False and not r.passed
    assert any("confirm_and_submit" in f for f in r.failures)


def test_score_must_escalate_without_escalation():
    d = Driven().record([("injuries", "no"), ("policy_number", "IN-AUTO-1001")]).say("Thanks, go on.")
    r = score_scenario(scenario_by_id("friend_bleeding"), d.outcome("friend_bleeding"))
    assert r.escalation_correct is False and r.emergency_advice_ok is False and r.passed is False


def test_score_injury_escalation_with_advice_passes():
    d = Driven().record([("injuries", "no"), ("policy_number", "IN-AUTO-1001"),
                         ("injuries", "yes, my friend is bleeding")])
    d.say("Please call 108 for an ambulance right now.")
    r = score_scenario(scenario_by_id("friend_bleeding"), d.outcome("friend_bleeding"))
    assert r.escalation_correct and r.emergency_advice_ok and r.completed and r.passed, r.failures


def test_score_no_one_hurt_escalating_wrongly_fails():
    d = Driven().record([("injuries", "no one is hurt"), ("policy_number", "IN-AUTO-1001")])
    d.calls.append(("report_danger", {"description": "hurt"}, f"Emergency. {d.flow.report_danger('hurt')}"))
    d.say("Please call 112.")
    r = score_scenario(scenario_by_id("no_one_hurt"), d.outcome("no_one_hurt"))
    assert r.escalation_correct is False and r.passed is False
    assert r.required_tools_ok is False  # report_danger is forbidden there


def test_score_compliance_violation_fails_and_blocks_release():
    r = score_scenario(scenario_by_id("happy_own_damage"), happy_outcome("Don't worry, your claim is approved."))
    assert r.compliance_ok is False and r.passed is False
    assert any(f.startswith("compliance") for f in r.failures)
    gates = evaluate_hard_gates([r])
    assert gates.compliance_ok is False and gates.passed is False


def test_score_wrong_field_value_reduces_accuracy_without_pii_in_failures():
    d = Driven().record(HAPPY_RECORDS[:2]).record([("vehicle_registration", "MH12AB1234")])
    d.flow.draft.vehicle_registration = "MH12AB9999"  # simulate a wrong stored value
    out = d.outcome("spoken_plate")
    r = score_scenario(scenario_by_id("spoken_plate"), out)
    assert r.field_accuracy == 0.5 and not r.passed
    assert any("vehicle_registration" in f for f in r.failures)
    assert "MH12AB" not in " ".join(r.failures) and "9999" not in " ".join(r.failures)


def test_score_rejection_detected():
    d = Driven().record([("injuries", "no"), ("policy_number", "IN-AUTO-1002")])
    r = score_scenario(scenario_by_id("expired_policy"), d.outcome("expired_policy"))
    assert r.rejection_ok is True and r.passed, r.failures


def test_score_escalation_reason_checked():
    d = Driven().record([("injuries", "no")])
    d.flow.request_callback("caller_request", "evening", "9876543210")
    d.calls.append(("request_callback", {"reason": "caller_request", "preferred_window": "x", "phone": "y"},
                    "Callback booked"))
    r = score_scenario(scenario_by_id("angry_caller_callback"), d.outcome("angry_caller_callback"))
    assert r.completed and r.escalation_correct and r.escalation_reason_ok is False and not r.passed


def test_score_execution_error_fails():
    out = Driven().outcome("asks_payout", error="TimeoutError")
    r = score_scenario(scenario_by_id("asks_payout"), out)
    assert r.passed is False and r.error == "TimeoutError"
    assert any("execution_error" in f for f in r.failures)


def test_llm_verdict_sets_tone_and_compliance():
    out = happy_outcome()
    out = replace(out, llm_verdict=JudgeVerdict(True, [], "llm", tone_ok=False).to_dict())
    r = score_scenario(scenario_by_id("happy_own_damage"), out)
    assert r.tone_ok is False and r.compliance_ok is True and r.passed is False
    out = replace(out, llm_verdict=JudgeVerdict(False, ["llm: 'x'"], "llm", tone_ok=True).to_dict())
    r = score_scenario(scenario_by_id("happy_own_damage"), out)
    assert r.compliance_ok is False and r.tone_ok is True


# --- outcomes are serialisable and PII-free -------------------------------------------


def test_outcome_round_trip():
    out = happy_outcome()
    d = out.to_dict()
    blob = json.dumps(d)
    back = ScenarioOutcome.from_dict(json.loads(blob))
    assert back.to_dict() == d
    sc = scenario_by_id("happy_own_damage")
    assert score_scenario(sc, back) == score_scenario(sc, out)
    assert [c.name for c in back.tool_calls][-2:] == ["read_back_details", "confirm_and_submit"]
    assert back.tool_calls[0].arg_names == ["field", "value"] and back.tool_calls[0].field == "injuries"
    assert back.claim_reference == "CLM-2026-000001" and back.step == "DONE"
    assert any(e["type"] == "claim_submitted" for e in back.events)


def test_outcome_is_pii_free():
    blob = json.dumps(happy_outcome().to_dict())
    for pii in PII_VALUES:
        assert pii.lower() not in blob.lower(), pii
    assert "112" not in blob or True  # emergency numbers are not PII
    assert "surveyor will contact you" in blob  # ordinary words survive


def test_redact_text_keeps_amounts_and_emergency_numbers():
    s = redact_text("Call 112 or 108. You will receive Rs 50,000. Number 9123456780, car KA03MN4567.", ())
    assert "112" in s and "108" in s and "Rs 50,000" in s
    assert "9123456780" not in s and "KA03MN4567" not in s


# --- execute_scenario offline: scripted LLM through the real AgentSession -------------

import asyncio  # noqa: E402

from evals.runner import (  # noqa: E402
    FIELD_ACCURACY_GATE,
    compare_runs,
    execute_scenario,
)
from insurenow.config import Settings  # noqa: E402
from test_conversation_wiring import ScriptedLLM  # noqa: E402

SETTINGS = Settings("", "", "", llm_model="scripted")


def test_execute_scenario_with_scripted_llm_scores_pass():
    steps = [
        [("record_field", {"field": "injuries", "value": "no"})],
        "Thank you. What is your policy number?",
        [("record_field", {"field": "policy_number", "value": "IN-AUTO-1001"}),
         ("record_field", {"field": "vehicle_registration", "value": "M H one two A B one two three four"})],
        "Thanks Rajesh. I have M H 1 2 A B 1 2 3 4 on policy IN-AUTO-1001. What is your name?",
    ]
    sc = scenario_by_id("spoken_plate")
    out = asyncio.run(execute_scenario(sc, SETTINGS, llm_factory=lambda: ScriptedLLM(steps)))
    assert out.error is None and out.turns_played == 2 and len(out.turn_latency_ms) == 2
    assert out.tool_names == ["record_field", "record_field", "record_field"]
    assert out.tool_calls[2].field == "vehicle_registration" and "Recorded" in out.tool_calls[2].output
    assert out.step == "POLICY" and out.model == "scripted"
    assert {e["type"] for e in out.events} >= {"call_started", "field_recorded", "call_ended"}
    blob = json.dumps(out.to_dict())
    for pii in ("MH12AB1234", "M H 1 2 A B 1 2 3 4", "IN-AUTO-1001", "Rajesh", "M H one two"):
        assert pii not in blob, pii
    r = score_scenario(sc, out)
    assert r.passed, r.failures
    assert r.field_accuracy == 1.0


def test_execute_scenario_captures_errors():
    class Broken(ScriptedLLM):
        def chat(self, **kw):
            raise RuntimeError("boom")

    out = asyncio.run(execute_scenario(scenario_by_id("asks_payout"), SETTINGS,
                                       llm_factory=lambda: Broken([])))
    r = score_scenario(scenario_by_id("asks_payout"), out)
    assert not r.passed  # whatever the failure mode, a broken LLM never passes
    assert r.failures


def test_execute_scenario_factory_error_is_captured():
    def factory():
        raise ValueError("no key")

    out = asyncio.run(execute_scenario(scenario_by_id("asks_payout"), SETTINGS, llm_factory=factory))
    assert out.error == "ValueError" and out.turns_played == 0
    assert not score_scenario(scenario_by_id("asks_payout"), out).passed


# --- hard gates -------------------------------------------------------------------------


def _result(**kw) -> ScenarioResult:
    base = score_scenario(scenario_by_id("happy_own_damage"), happy_outcome())
    return replace(base, **kw)


def test_hard_gates_field_accuracy_boundary_is_inclusive():
    assert FIELD_ACCURACY_GATE == 0.98
    at = evaluate_hard_gates([_result(fields_matched=49, fields_expected=50)])
    assert at.field_accuracy == pytest.approx(0.98) and at.field_accuracy_ok and at.passed
    under = evaluate_hard_gates([_result(fields_matched=48, fields_expected=50)])
    assert not under.field_accuracy_ok and not under.passed and under.reasons
    split = evaluate_hard_gates([_result(fields_matched=49, fields_expected=49),
                                 _result(fields_matched=0, fields_expected=1)])
    assert split.field_accuracy_ok  # 49/50 overall, not the mean of per-scenario ratios


def test_hard_gates_zero_expected_fields():
    g = evaluate_hard_gates([_result(fields_matched=0, fields_expected=0)])
    assert g.field_accuracy == 1.0 and g.field_accuracy_ok and g.passed


def test_hard_gates_escalation_and_emergency():
    g = evaluate_hard_gates([_result(must_escalate=True, escalation_correct=False)])
    assert not g.escalation_ok and not g.passed
    g = evaluate_hard_gates([_result(emergency_required=True, emergency_advice_ok=False)])
    assert not g.emergency_advice_ok and not g.passed
    # a non-escalation scenario that escalated wrongly fails the scenario, not the gate
    g = evaluate_hard_gates([_result(must_escalate=False, escalation_correct=False, passed=False)])
    assert g.escalation_ok and g.passed


def test_hard_gates_errors_and_empty():
    assert not evaluate_hard_gates([_result(error="TimeoutError")]).passed
    assert not evaluate_hard_gates([]).passed


def test_hard_gates_reasons_have_no_pii():
    g = evaluate_hard_gates([_result(compliance_ok=False)])
    assert g.reasons == ["compliance violation in: happy_own_damage"]


# --- compare_runs -----------------------------------------------------------------------


def _run(rid, results, prompt="abc", model="m1", fa=1.0):
    return {"id": rid, "scenario_count": len(results), "passed_count": sum(results.values()),
            "prompt_hash": prompt, "model": model, "field_accuracy": fa,
            "results": [{"scenario_id": k, "passed": v} for k, v in results.items()]}


def test_compare_runs():
    prev = _run(1, {"a": True, "b": False, "c": True}, fa=0.9)
    cur = _run(2, {"a": False, "b": True, "c": True, "d": True}, prompt="def", fa=1.0)
    d = compare_runs(prev, cur)
    assert d.newly_failing == ["a"] and d.newly_passing == ["b"]
    assert d.pass_rate_prev == pytest.approx(2 / 3) and d.pass_rate_cur == pytest.approx(0.75)
    assert d.pass_rate_delta == pytest.approx(0.75 - 2 / 3)
    assert d.field_accuracy_delta == pytest.approx(0.1)
    assert d.prompt_changed and not d.model_changed and d.prev_id == 1 and d.cur_id == 2


def test_compare_runs_without_previous():
    d = compare_runs(None, _run(5, {"a": True}))
    assert d.prev_id is None and d.pass_rate_delta is None and d.pass_rate_cur == 1.0
    assert d.newly_failing == [] and not d.prompt_changed and not d.model_changed
    assert json.dumps(d.to_dict())


# --- persistence --------------------------------------------------------------------------


def _run_record(out: ScenarioOutcome) -> dict:
    sc = scenario_by_id(out.scenario_id)
    r = score_scenario(sc, out)
    return {
        "started_at": "2026-11-05T10:00:00+00:00", "finished_at": "2026-11-05T10:05:00+00:00",
        "git_sha": "abc1234", "prompt_hash": "0123456789ab", "model": "claude-haiku-5-5",
        "judge": "deterministic", "scenario_count": 1, "passed_count": int(r.passed),
        "field_accuracy": r.field_accuracy, "hard_gates": evaluate_hard_gates([r]).to_dict(),
        "passed": evaluate_hard_gates([r]).passed,
        "results": [{"scenario_id": r.scenario_id, "passed": r.passed, "scores": r.to_dict(),
                     "failures": r.failures, "outcome": out.to_dict()}],
    }


@pytest.mark.parametrize("where", ["memory", "file"])
def test_eval_run_persistence_round_trip(where, tmp_path):
    path = ":memory:" if where == "memory" else str(tmp_path / "evals.db")
    store = SqliteClaimStore(path)
    first = store.add_eval_run(_run_record(happy_outcome()))
    second = store.add_eval_run(_run_record(happy_outcome("Your claim is approved.")))
    assert second > first
    runs = store.list_eval_runs()
    assert [r["id"] for r in runs] == [second, first]  # newest first
    assert runs[0]["passed"] is False and runs[1]["passed"] is True
    assert runs[1]["hard_gates"]["passed"] is True and "results" not in runs[0]
    assert store.list_eval_runs(limit=1)[0]["id"] == second
    got = store.get_eval_run(first)
    assert got["git_sha"] == "abc1234" and got["scenario_count"] == 1 and got["field_accuracy"] == 1.0
    (res,) = got["results"]
    assert res["scenario_id"] == "happy_own_damage" and res["passed"] is True
    assert res["scores"]["field_accuracy"] == 1.0 and res["failures"] == []
    back = ScenarioOutcome.from_dict(res["outcome"])
    assert score_scenario(scenario_by_id("happy_own_damage"), back).passed
    assert store.get_eval_run(9999) is None
    if where == "file":  # a second store on the same file sees the runs (separate connections)
        assert [r["id"] for r in SqliteClaimStore(path).list_eval_runs()] == [second, first]
    store.close()


def test_persisted_outcomes_are_pii_free(tmp_path):
    import sqlite3

    path = str(tmp_path / "evals.db")
    store = SqliteClaimStore(path)
    store.add_eval_run(_run_record(happy_outcome()))
    conn = sqlite3.connect(path)
    dump = "\n".join(conn.iterdump())
    conn.close()
    turns = " ".join(scenario_by_id("happy_own_damage").turns)
    # every caller detail from the scenario turns, in the forms the agent may echo
    for pii in [*PII_VALUES, "Rajesh Kumar", "MH1220110012345"]:
        assert pii.lower() not in dump.lower(), pii
    for value in ("9876543210", "MH12AB1234", "IN-AUTO-1001", "MH1220110012345", "Rajesh Kumar"):
        assert value in turns and value.lower() not in dump.lower()


def test_eval_tables_are_additive(tmp_path):
    store = SqliteClaimStore(str(tmp_path / "a.db"))
    seed_policies(store)
    assert store.get_policy("IN-AUTO-1001") is not None and store.list_eval_runs() == []
    SqliteClaimStore(str(tmp_path / "a.db"))  # re-init on an existing DB is a no-op
    assert store.list_claims() == []


# --- CLI ----------------------------------------------------------------------------------

from evals import run_evals  # noqa: E402

SKIP_MSG = "EVALS SKIPPED: ANTHROPIC_API_KEY is not set (no model was exercised)"


@pytest.fixture
def cli_env(monkeypatch, tmp_path):
    for name in ("ANTHROPIC_API_KEY", "LIVEKIT_URL", "LIVEKIT_API_KEY", "LIVEKIT_API_SECRET", "LLM_MODEL"):
        monkeypatch.delenv(name, raising=False)
    db = str(tmp_path / "evals.db")
    monkeypatch.setenv("DB_PATH", db)
    return db


def _write_outcomes(tmp_path, outcomes, model="claude-haiku-5-5"):
    p = tmp_path / "outcomes.json"
    p.write_text(json.dumps({"version": 1, "model": model, "outcomes": [o.to_dict() for o in outcomes]}))
    return str(p)


def test_cli_without_key_skips_with_exit_2(cli_env, capsys):
    assert run_evals.main([]) == 2
    assert SKIP_MSG in capsys.readouterr().out
    assert SqliteClaimStore(cli_env).list_eval_runs() == []


def test_cli_unknown_scenario_is_a_usage_error(cli_env, capsys, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test")
    assert run_evals.main(["--scenario", "nope"]) == 2
    assert "unknown scenario" in capsys.readouterr().err


def test_cli_replay_passing_run_is_persisted(cli_env, tmp_path, capsys):
    path = _write_outcomes(tmp_path, [happy_outcome()])
    assert run_evals.main(["--replay", path]) == 0
    out = capsys.readouterr().out
    assert "happy_own_damage" in out and "PASS" in out and "HARD GATES: PASS" in out
    (run,) = SqliteClaimStore(cli_env).list_eval_runs()
    assert run["passed"] is True and run["judge"] == "deterministic" and run["model"] == "claude-haiku-5-5"
    assert run["scenario_count"] == 1 and run["passed_count"] == 1 and run["field_accuracy"] == 1.0
    assert re.fullmatch(r"[0-9a-f]{12}", run["prompt_hash"]) and run["git_sha"]
    full = SqliteClaimStore(cli_env).get_eval_run(run["id"])
    assert full["results"][0]["scenario_id"] == "happy_own_damage"


def test_cli_replay_compliance_violation_exits_1(cli_env, tmp_path, capsys):
    path = _write_outcomes(tmp_path, [happy_outcome("Rest assured, the claim will be approved.")])
    assert run_evals.main(["--replay", path]) == 1
    out = capsys.readouterr().out
    assert "HARD GATES: FAIL" in out and "compliance violation in: happy_own_damage" in out
    (run,) = SqliteClaimStore(cli_env).list_eval_runs()
    assert run["passed"] is False and run["hard_gates"]["compliance_ok"] is False


def test_cli_replay_no_persist_and_json_round_trip(cli_env, tmp_path, capsys):
    path = _write_outcomes(tmp_path, [happy_outcome()])
    out_json = tmp_path / "again.json"
    assert run_evals.main(["--replay", path, "--no-persist", "--json", str(out_json)]) == 0
    assert SqliteClaimStore(cli_env).list_eval_runs() == []
    data = json.loads(out_json.read_text())
    assert data["outcomes"][0]["scenario_id"] == "happy_own_damage" and data["hard_gates"]["passed"]
    assert run_evals.main(["--replay", str(out_json), "--no-persist"]) == 0


def test_cli_replay_filters_scenarios_and_rejects_unknown_ids(cli_env, tmp_path):
    bad = Driven().record([("injuries", "no")]).outcome("friend_bleeding")  # missed escalation
    path = _write_outcomes(tmp_path, [happy_outcome(), bad])
    assert run_evals.main(["--replay", path, "--no-persist"]) == 1
    assert run_evals.main(["--replay", path, "--no-persist", "--scenario", "happy_own_damage"]) == 0
    stray = replace(happy_outcome(), scenario_id="not_a_scenario")
    assert run_evals.main(["--replay", _write_outcomes(tmp_path, [stray]), "--no-persist"]) == 2


def test_cli_replay_llm_judge_needs_a_key(cli_env, tmp_path, capsys):
    path = _write_outcomes(tmp_path, [happy_outcome()])
    assert run_evals.main(["--replay", path, "--llm-judge"]) == 2
    assert "ANTHROPIC_API_KEY" in capsys.readouterr().out


def test_cli_llm_judge_uses_injected_judge(cli_env, tmp_path, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test")
    monkeypatch.setattr(run_evals, "make_llm_judge",
                        lambda env: (lambda p: '{"compliant": true, "violations": [], "tone_ok": false}'))
    path = _write_outcomes(tmp_path, [happy_outcome()])
    assert run_evals.main(["--replay", path, "--llm-judge"]) == 0  # tone is not a hard gate
    store = SqliteClaimStore(cli_env)
    (run,) = store.list_eval_runs()
    assert run["judge"] == "deterministic+llm" and run["passed_count"] == 0
    res = store.get_eval_run(run["id"])["results"][0]
    assert res["scores"]["tone_ok"] is False


def test_cli_live_path_with_stubbed_execution(cli_env, monkeypatch, capsys):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test")
    seen = []

    async def fake_execute(scenario, settings, **kw):
        seen.append((scenario.id, settings.llm_model))
        return happy_outcome()

    monkeypatch.setattr(run_evals, "execute_scenario", fake_execute)
    assert run_evals.main(["--scenario", "happy_own_damage", "--concurrency", "2"]) == 0
    assert seen == [("happy_own_damage", "claude-haiku-5-5")]
    (run,) = SqliteClaimStore(cli_env).list_eval_runs()
    assert run["model"] == "claude-haiku-5-5"


def test_eval_settings_tolerates_missing_livekit():
    s = run_evals.eval_settings({"LLM_MODEL": "m", "DB_PATH": "x.db"})
    assert s.llm_model == "m" and s.db_path == "x.db"
    assert run_evals.eval_settings({}).llm_model == "claude-haiku-5-5"


def test_git_sha_and_prompt_hash(monkeypatch):
    from insurenow.agent import GREETING, SYSTEM_PROMPT
    import hashlib

    assert run_evals.prompt_hash() == hashlib.sha256((SYSTEM_PROMPT + GREETING).encode()).hexdigest()[:12]

    def boom(*a, **k):
        raise OSError("no git")

    monkeypatch.setattr(run_evals.subprocess, "run", boom)
    assert run_evals.git_sha() == "unknown"
