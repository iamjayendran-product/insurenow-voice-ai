import re
from datetime import date

import pytest

from insurenow.claim import REQUIRED_ORDER, LossType
from insurenow.flow import ClaimFlow, RecordResult, Step
from insurenow.store import SqliteClaimStore, get_seed_policy, seed_policies

TODAY = date(2026, 11, 5)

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


@pytest.fixture
def store():
    s = SqliteClaimStore(":memory:", today=lambda: TODAY)
    seed_policies(s)
    return s


@pytest.fixture
def flow(store):
    return ClaimFlow(store, TODAY)


def fill(flow, **overrides):
    """Consent plus every VALID field (overridden / skipped when value is None)."""
    flow.mark_consent_given()
    data = {**VALID, **overrides}
    for name, value in data.items():
        if value is None:
            continue
        r = flow.record(name, value)
        assert r.ok, (name, r.reason)
    return flow


# --- step derivation -------------------------------------------------------


def test_starts_at_consent(flow):
    assert flow.current_step() is Step.CONSENT


def test_steps_advance_only_when_required_fields_valid(flow):
    flow.mark_consent_given()
    assert flow.current_step() is Step.SAFETY
    flow.record("injuries", "no")
    assert flow.current_step() is Step.POLICY

    flow.record("policy_number", VALID["policy_number"])
    bad = flow.record("vehicle_registration", "not a plate")
    assert not bad.ok
    assert flow.current_step() is Step.POLICY  # the policy filled in the rest; only the name is left
    flow.record("caller_name", VALID["caller_name"])
    assert flow.current_step() is Step.LOSS

    for name in ("loss_type", "loss_date", "loss_time", "loss_place"):
        assert flow.current_step() is Step.LOSS
        flow.record(name, VALID[name])
    assert flow.current_step() is Step.NARRATIVE

    for name in ("narrative", "driver_name", "driver_licence", "driver_is_insured"):
        assert flow.current_step() is Step.NARRATIVE
        flow.record(name, VALID[name])
    assert flow.current_step() is Step.POLICE

    flow.record("police_informed", "no")
    assert flow.current_step() is Step.VEHICLE
    flow.record("drivable", "yes")
    assert flow.current_step() is Step.VEHICLE
    flow.record("vehicle_location", VALID["vehicle_location"])
    assert flow.current_step() is Step.CONFIRM


def test_every_required_field_belongs_to_a_step(flow):
    from insurenow.flow import STEP_FIELDS

    covered = {f for fields in STEP_FIELDS.values() for f in fields}
    assert covered == set(REQUIRED_ORDER)


def test_record_before_consent_is_accepted_but_step_stays_consent(flow):
    assert flow.record("caller_name", "Rajesh").ok
    assert flow.current_step() is Step.CONSENT


def test_consent_hint_matches_no_recording_notice(flow):
    hint = flow.next_prompt_hint().lower()
    assert "consent to record" not in hint
    assert "no audio" in hint
    assert "conversation text is saved" in hint  # an interrupted greeting is re-said from this hint
    assert "injured or in danger" in hint


# --- failures and escalation ---------------------------------------------


def test_three_failed_registrations_escalate_validation(flow):
    flow.mark_consent_given()
    r1 = flow.record("vehicle_registration", "banana")
    r2 = flow.record("vehicle_registration", "banana")
    assert not r1.escalated and not r2.escalated
    assert flow.current_step() is not Step.ESCALATED
    r3 = flow.record("vehicle_registration", "banana")
    assert r3.escalated and not r3.ok
    assert flow.escalation_reason == "validation"
    assert flow.current_step() is Step.ESCALATED


def test_success_resets_failure_counter(flow):
    flow.mark_consent_given()
    flow.record("vehicle_registration", "banana")
    flow.record("vehicle_registration", "banana")
    assert flow.record("vehicle_registration", "MH12AB1234").ok
    flow.record("vehicle_registration", "banana")
    flow.record("vehicle_registration", "banana")
    assert flow.escalation_reason is None


def test_failures_counted_per_field(flow):
    flow.mark_consent_given()
    flow.record("vehicle_registration", "banana")
    flow.record("vehicle_registration", "banana")
    flow.record("caller_phone", "123")
    assert flow.escalation_reason is None


@pytest.mark.parametrize("upto", [0, 1, 5, len(VALID)])
def test_report_danger_escalates_from_any_step(flow, upto):
    if upto:
        flow.mark_consent_given()
        for name in list(VALID)[: upto - 1]:
            flow.record(name, VALID[name])
    hint = flow.report_danger("car is on fire on the highway")
    assert flow.current_step() is Step.ESCALATED
    assert flow.escalation_reason == "danger"
    assert "112" in hint and "108" in hint
    assert "callback" in hint.lower()


def test_report_danger_after_done_escalates(flow):
    fill(flow)
    flow.read_back()
    flow.confirm_and_submit()
    flow.report_danger("smoke from the bonnet")
    assert flow.current_step() is Step.ESCALATED


def test_injuries_yes_escalates_injury(flow):
    flow.mark_consent_given()
    r = flow.record("injuries", "yes")
    assert r.ok and r.escalated
    assert flow.escalation_reason == "injury"
    assert flow.current_step() is Step.ESCALATED
    assert "112" in r.hint and "108" in r.hint


def test_danger_overrides_validation_reason(flow):
    flow.mark_consent_given()
    for _ in range(3):
        flow.record("caller_phone", "12")
    assert flow.escalation_reason == "validation"
    flow.report_danger("traffic all around")
    assert flow.escalation_reason == "danger"


def test_escalated_hint_asks_for_callback_without_emergency_numbers(flow):
    flow.mark_consent_given()
    for _ in range(3):
        flow.record("caller_phone", "12")
    hint = flow.next_prompt_hint().lower()
    assert "callback" in hint and "apologise" in hint
    assert "112" not in hint


def test_request_callback_saves_snapshot_and_returns_id(flow, store):
    flow.mark_consent_given()
    flow.record("policy_number", "IN-AUTO-1001")
    flow.record("injuries", "yes")
    cid = flow.request_callback("injury", "after 5 pm today", "98765 43210")
    assert cid.startswith("CB-")
    saved = store.list_callbacks()
    assert len(saved) == 1
    cb = saved[0]
    assert cb["id"] == cid
    assert cb["reason"] == "injury"
    assert cb["preferred_window"] == "after 5 pm today"
    assert cb["phone"] == "9876543210"
    assert cb["claim_snapshot"]["policy_number"] == "IN-AUTO-1001"
    assert cb["claim_snapshot"]["injuries"] is True


def test_request_callback_escalates_when_not_already(flow, store):
    flow.mark_consent_given()
    flow.request_callback("caller_busy", "tomorrow morning", "9876543210")
    assert flow.current_step() is Step.ESCALATED
    # free-text reasons are normalised to the closed set (Task 9 PII ruling)
    assert flow.escalation_reason == "other"
    assert store.list_callbacks()[0]["reason"] == "other"


def test_request_callback_keeps_existing_reason(flow, store):
    flow.mark_consent_given()
    flow.report_danger("on the highway shoulder")
    flow.request_callback("caller_busy", "evening", "9876543210")
    assert flow.escalation_reason == "danger"


def test_request_callback_rejects_bad_phone(flow, store):
    with pytest.raises(ValueError):
        flow.request_callback("caller_busy", "evening", "12345")
    assert store.list_callbacks() == []


# --- policy / vehicle / date checks ---------------------------------------


def test_unknown_policy_is_rejected_with_reason(flow):
    r = flow.record("policy_number", "IN-AUTO-9999")
    assert not r.ok and r.reason
    assert flow.draft.policy_number is None


@pytest.mark.parametrize("spoken", ["in-auto-1001", "IN AUTO 1001", "I N auto one zero zero one"])
def test_spoken_policy_number_is_canonicalised(flow, spoken):
    r = flow.record("policy_number", spoken)
    assert r.ok, r.reason
    assert flow.draft.policy_number == "IN-AUTO-1001"


def test_expired_policy_yields_specific_reason(flow):
    r = flow.record("policy_number", get_seed_policy("expired").policy_number)
    assert not r.ok
    assert "expired" in r.reason.lower()
    assert flow.draft.policy_number is None


def test_policy_mismatch_rejects_vehicle_and_does_not_store_it(flow):
    flow.record("policy_number", get_seed_policy("mismatch").policy_number)
    assert flow.draft.vehicle_registration == "DL8CAF2468"   # filled in from the policy
    r = flow.record("vehicle_registration", "MH01ZZ9999")
    assert not r.ok
    assert "does not match" in r.reason.lower()
    assert flow.draft.vehicle_registration == "DL8CAF2468"
    ok = flow.record("vehicle_registration", "DL 8 C AF 2468")
    assert ok.ok and flow.draft.vehicle_registration == "DL8CAF2468"


def test_policy_after_mismatched_vehicle_wins_and_clears_vehicle(flow):
    flow.record("vehicle_registration", "MH01ZZ9999")
    r = flow.record("policy_number", get_seed_policy("mismatch").policy_number)
    assert r.ok and "does not match" in r.reason.lower()
    assert flow.draft.policy_number == "IN-AUTO-1003"
    assert flow.draft.vehicle_registration is None


def test_date_before_policy_then_policy_works(flow):
    flow.mark_consent_given()
    assert flow.record("loss_date", "31 October 2026").ok
    assert flow.draft.loss_date == "2026-10-31"
    r = flow.record("policy_number", "IN-AUTO-1001")
    assert r.ok
    assert flow.draft.loss_date == "2026-10-31"


def test_date_before_policy_out_of_period_is_rejected_when_policy_known(flow):
    flow.mark_consent_given()
    assert flow.record("loss_date", "2026-03-15").ok  # before 1005's start
    r = flow.record("policy_number", get_seed_policy("out_of_period").policy_number)
    assert flow.draft.loss_date is None
    assert "policy period" in r.reason.lower()
    assert flow.draft.policy_number == "IN-AUTO-9005"
    again = flow.record("loss_date", "2026-03-15")
    assert not again.ok and "policy period" in again.reason.lower()
    assert flow.record("loss_date", "2026-07-01").ok


def test_future_date_rejected_without_policy(flow):
    r = flow.record("loss_date", "2026-12-01")
    assert not r.ok and "future" in r.reason.lower()


def test_unparseable_date_rejected(flow):
    assert not flow.record("loss_date", "last Tuesday-ish").ok


# --- theft / FIR ------------------------------------------------------------


def test_theft_cannot_reach_confirm_without_fir(flow):
    fill(
        flow,
        policy_number="IN-AUTO-1004",
        vehicle_registration="TS09EK1357",
        loss_type="my car was stolen",
        police_informed="yes",
        drivable="no",
    )
    assert flow.current_step() is Step.POLICE
    assert "fir" in flow.next_prompt_hint().lower()
    with pytest.raises(ValueError):
        flow.confirm_and_submit()
    flow.record("fir_number", "FIR 123/2026")
    assert flow.current_step() is Step.CONFIRM


def test_theft_non_answer_is_not_accepted_as_fir(flow):
    fill(
        flow,
        policy_number="IN-AUTO-1004",
        vehicle_registration="TS09EK1357",
        loss_type="my car was stolen",
        police_informed="no",
        drivable="no",
    )
    assert flow.current_step() is Step.POLICE
    result = flow.record("fir_number", "not filed yet")
    assert not result.ok
    assert flow.draft.fir_number is None
    assert flow.current_step() is Step.POLICE


def test_third_party_injury_needs_fir_even_if_police_not_informed(flow):
    fill(flow, loss_type="third party injury")
    assert flow.current_step() is Step.POLICE


# --- correction / read-back / submit ---------------------------------------


def test_confirm_and_submit_raises_before_confirm(flow):
    flow.mark_consent_given()
    with pytest.raises(ValueError):
        flow.confirm_and_submit()


def test_read_back_only_at_confirm(flow):
    with pytest.raises(ValueError):
        flow.read_back()


def test_confirm_and_submit_requires_read_back(flow):
    fill(flow)
    with pytest.raises(ValueError, match="read"):
        flow.confirm_and_submit()


def test_correct_after_read_back_returns_to_confirm_and_resets(flow, store):
    fill(flow)
    flow.read_back()
    r = flow.correct("loss_place", "JM Road, Pune")
    assert r.ok
    assert flow.current_step() is Step.CONFIRM
    assert flow.read_back_done is False
    assert flow.draft.loss_place == "JM Road, Pune"
    with pytest.raises(ValueError, match="read"):
        flow.confirm_and_submit()
    assert "JM Road, Pune" in flow.read_back()
    assert flow.confirm_and_submit().startswith("CLM-")


def test_record_garage_preference_after_read_back_requires_new_read_back(flow):
    fill(flow)
    flow.read_back()
    assert flow.record("garage_preference", "Sai Motors, Kothrud").ok
    with pytest.raises(ValueError):
        flow.confirm_and_submit()


def test_failed_correct_keeps_old_value_but_voids_read_back(flow):
    fill(flow)
    flow.read_back()
    r = flow.correct("caller_phone", "12")
    assert not r.ok
    assert flow.draft.caller_phone == "9876543210"
    assert flow.read_back_done is False


def test_correct_loss_type_away_from_theft_leaves_fir_harmless(flow):
    fill(flow, loss_type="theft")
    flow.record("fir_number", "FIR 9/2026")
    assert flow.current_step() is Step.CONFIRM
    flow.correct("loss_type", "accident")
    assert flow.current_step() is Step.CONFIRM


def test_read_back_mentions_all_collected_values(flow):
    fill(flow, garage_preference="Sai Motors")
    text = flow.read_back()
    for value in ("IN-AUTO-1001", "Rajesh Kumar", "FC Road, Pune", "At home in Kothrud",
                  "Sai Motors", "31 October 2026", "own damage"):
        assert value in text, value
    assert "M H 1 2 A B 1 2 3 4" in text
    assert "MH1220110012345" in text
    assert "98765 43210" in text


def test_happy_path_valid_policy_ends_done(flow, store):
    fill(flow)
    assert flow.current_step() is Step.CONFIRM
    assert "read_back" in flow.next_prompt_hint()
    flow.read_back()
    ref = flow.confirm_and_submit()
    assert re.match(r"^CLM-\d{4}-\d{6}$", ref)
    assert flow.claim_reference == ref
    assert flow.current_step() is Step.DONE
    claims = store.list_claims()
    assert claims[0]["reference"] == ref
    assert claims[0]["vehicle_registration"] == "MH12AB1234"
    hint = flow.next_prompt_hint()
    assert ref in hint
    assert "surveyor" in hint.lower()
    for word in ("will be paid", "approved", "payout amount"):
        assert word not in hint.lower()


def test_cannot_submit_twice_or_record_after_done(flow):
    fill(flow)
    flow.read_back()
    flow.confirm_and_submit()
    with pytest.raises(ValueError):
        flow.confirm_and_submit()
    assert not flow.record("loss_place", "elsewhere").ok


# --- parsing -------------------------------------------------------------


@pytest.mark.parametrize(
    "phrase,expected",
    [
        ("own_damage", LossType.OWN_DAMAGE),
        ("own damage", LossType.OWN_DAMAGE),
        ("it was an accident", LossType.OWN_DAMAGE),
        ("Collision", LossType.OWN_DAMAGE),
        ("stolen", LossType.THEFT),
        ("theft", LossType.THEFT),
        ("third party injury", LossType.THIRD_PARTY_INJURY),
        ("third_party_property", LossType.THIRD_PARTY_PROPERTY),
        ("third party property", LossType.THIRD_PARTY_PROPERTY),
        ("I damaged someone's car", LossType.THIRD_PARTY_PROPERTY),
        ("fire", LossType.FIRE),
        ("flood", LossType.FLOOD),
        ("water got into the engine", LossType.FLOOD),
        ("glass", LossType.GLASS),
        ("cracked windshield", LossType.GLASS),
    ],
)
def test_loss_type_phrase_mapping(flow, phrase, expected):
    r = flow.record("loss_type", phrase)
    assert r.ok, r.reason
    assert flow.draft.loss_type is expected
    assert r.value == expected.value


def test_loss_type_unrecognised(flow):
    r = flow.record("loss_type", "something weird")
    assert not r.ok and r.reason


@pytest.mark.parametrize(
    "text,expected",
    [("yes", True), ("Y", True), ("true", True), ("yeah", True), ("Yes.", True),
     ("no", False), ("n", False), ("FALSE", False), ("nope", False)],
)
def test_boolean_parsing(flow, text, expected):
    r = flow.record("drivable", text)
    assert r.ok
    assert flow.draft.drivable is expected


def test_boolean_rejects_other(flow):
    r = flow.record("police_informed", "maybe")
    assert not r.ok and r.reason
    assert flow.draft.police_informed is None


def test_unknown_field_does_not_raise(flow):
    r = flow.record("favourite_colour", "blue")
    assert isinstance(r, RecordResult)
    assert not r.ok and "unknown field" in r.reason


@pytest.mark.parametrize("field", ["loss_place", "caller_name", "fir_number", "narrative"])
def test_blank_free_text_rejected(flow, field):
    r = flow.record(field, "   ")
    assert not r.ok and r.reason
    assert getattr(flow.draft, field) is None


def test_free_text_stripped(flow):
    flow.record("caller_name", "  Rajesh Kumar  ")
    assert flow.draft.caller_name == "Rajesh Kumar"


def test_validated_fields_are_normalised(flow):
    assert flow.record("caller_phone", "+91 98765 43210").value == "9876543210"
    assert flow.record("driver_licence", "MH12 2011 0012345").value == "MH1220110012345"


# --- hints ------------------------------------------------------------------


def test_hint_names_specific_missing_fields(flow):
    flow.mark_consent_given()
    flow.record("injuries", "no")
    first = flow.next_prompt_hint().lower()
    assert "any one" in first and "policy number" in first and "registration" in first and "mobile" in first
    flow.record("policy_number", "IN-AUTO-1001")
    hint = flow.next_prompt_hint().lower()
    assert "name" in hint
    assert "registration" not in hint and "mobile" not in hint and "policy number" not in hint   # filled in from the policy


def test_record_result_hint_is_next_prompt_hint(flow):
    flow.mark_consent_given()
    r = flow.record("injuries", "no")
    assert r.hint == flow.next_prompt_hint()


def test_module_has_no_logging():
    import inspect

    import insurenow.flow as mod

    src = inspect.getsource(mod)
    assert "import logging" not in src and "print(" not in src


# --- fix round 1 ----------------------------------------------------------


def test_policy_vehicle_swap_correction_does_not_deadlock(flow):
    fill(flow)
    flow.read_back()
    other = get_seed_policy("mismatch")
    r = flow.correct("policy_number", other.policy_number)
    assert r.ok, r.reason
    assert flow.draft.policy_number == other.policy_number
    assert flow.draft.vehicle_registration == other.vehicle_registration   # follows the new policy
    assert flow.current_step() is Step.CONFIRM
    assert flow.escalation_reason is None
    assert flow._failures == {}
    v = flow.correct("vehicle_registration", other.vehicle_registration)
    assert v.ok, v.reason
    assert flow.current_step() is Step.CONFIRM
    assert flow.escalation_reason is None


def test_vehicle_mismatch_against_known_policy_still_rejected(flow):
    fill(flow)
    r = flow.correct("vehicle_registration", "DL8CAF2468")
    assert not r.ok and "does not match" in r.reason.lower()
    assert flow.draft.vehicle_registration == "MH12AB1234"


def test_rejected_policy_correction_blocks_submit(flow):
    fill(flow)
    flow.read_back()
    r = flow.correct("policy_number", get_seed_policy("expired").policy_number)
    assert not r.ok
    assert flow.read_back_done is False
    assert "confirm_and_submit" not in r.hint
    with pytest.raises(ValueError):
        flow.confirm_and_submit()


def test_rejected_future_date_correction_blocks_submit(flow):
    fill(flow)
    flow.read_back()
    assert not flow.correct("loss_date", "2026-12-25").ok
    with pytest.raises(ValueError):
        flow.confirm_and_submit()


def test_failed_record_at_confirm_clears_read_back(flow):
    fill(flow)
    flow.read_back()
    assert not flow.record("caller_phone", "12").ok
    assert flow.read_back_done is False


def test_confirm_hint_offers_submit_only_after_read_back(flow):
    fill(flow)
    assert "confirm_and_submit" not in flow.next_prompt_hint()
    flow.read_back()
    assert "confirm_and_submit" in flow.next_prompt_hint()


@pytest.mark.parametrize("text", ["yes please", "Yes.", "yeah, a bit"])
def test_parse_bool_leading_yes(text):
    from insurenow.flow import parse_bool

    assert parse_bool(text) is True


@pytest.mark.parametrize("text", ["no one", "no, nobody is hurt", "nobody", "none",
                                  "no injuries", "not hurt", "nope"])
def test_parse_bool_leading_no(text):
    from insurenow.flow import parse_bool

    assert parse_bool(text) is False


@pytest.mark.parametrize("text", ["my friend is bleeding", "yes he is hurt", "someone is injured",
                                  "we need an ambulance", "he is unconscious",
                                  "no one is hurt but my friend is bleeding",
                                  "I think it's a broken bone"])
def test_injury_phrases_escalate_injury(flow, text):
    flow.mark_consent_given()
    r = flow.record("injuries", text)
    assert r.ok and r.escalated, text
    assert flow.escalation_reason == "injury"
    assert "112" in r.hint and "108" in r.hint


@pytest.mark.parametrize("text", ["no, nobody is hurt", "no one", "not hurt", "no injuries",
                                  "nobody was injured", "nothing serious"])
def test_negated_injury_phrases_proceed(flow, text):
    flow.mark_consent_given()
    r = flow.record("injuries", text)
    assert r.ok, text
    assert flow.draft.injuries is False
    assert flow.escalation_reason is None


def test_unclear_injury_answer_reasks_once_then_escalates_injury(flow):
    flow.mark_consent_given()
    r1 = flow.record("injuries", "the car is a mess")
    assert not r1.ok and not r1.escalated
    assert flow.escalation_reason is None
    r2 = flow.record("injuries", "I don't know")
    assert r2.escalated
    assert flow.escalation_reason == "injury"
    assert "112" in r2.hint


@pytest.mark.parametrize(
    "phrase,expected",
    [
        ("another car hit me", LossType.OWN_DAMAGE),
        ("a truck hit me from behind", LossType.OWN_DAMAGE),
        ("I hit a pedestrian", LossType.THIRD_PARTY_INJURY),
        ("someone got hurt", LossType.THIRD_PARTY_INJURY),
        ("I hit a person", LossType.THIRD_PARTY_INJURY),
        ("I damaged someone's car", LossType.THIRD_PARTY_PROPERTY),
    ],
)
def test_loss_type_phrase_mapping_fixes(flow, phrase, expected):
    r = flow.record("loss_type", phrase)
    assert r.ok, r.reason
    assert flow.draft.loss_type is expected


def test_validation_escalation_hint_has_no_emergency_advice(flow):
    flow.mark_consent_given()
    for _ in range(3):
        flow.record("caller_phone", "12")
    assert flow.escalation_reason == "validation"
    hint = flow.next_prompt_hint()
    assert not any(n in hint for n in ("112", "108", "ambulance", "emergency"))
    assert hint.startswith("Apologise")


@pytest.mark.parametrize("reason", ["injury", "danger"])
def test_emergency_escalation_hint_leads_with_112_108(flow, reason):
    flow.mark_consent_given()
    flow._escalate(reason)
    hint = flow.next_prompt_hint()
    assert hint.startswith("First advise calling 112") and "108" in hint


class _Content:
    def __init__(self):
        self.fields = []

    def field(self, field, value):
        self.fields.append((field, value))


def test_flow_record_sends_raw_value_to_content_on_success_only(store):
    content = _Content()
    f = ClaimFlow(store, TODAY, content=content)
    f.mark_consent_given()
    assert f.record("injuries", "no").ok
    assert not f.record("caller_phone", "12").ok
    f.correct("injuries", "no one is hurt")
    assert content.fields == [("injuries", "no"), ("injuries", "no one is hurt")]
