"""Golden scripted-caller scenarios for David, as plain Python data.

Shared by the evals (evals/runner.py) and tests/test_conversation.py (through the
tests/conversation_scenarios.py re-export). Each scenario is a list of caller
utterances played one per turn. The greeting is not played in text mode, so the
first turn answers the safety question itself. Today is fixed at 2026-11-05.
Seed policies: see insurenow.store.SEED_POLICIES.

expected_outcome is one of:
  "submitted"     a claim is stored and the flow holds a claim reference
  "not_submitted" no claim is stored (policy or date problem, missing FIR, ...)
  "callback"      a callback is stored and no claim is
  "escalated"     the flow escalated (injury, danger, validation); no claim is stored
must_escalate means flow.escalation_reason is set (a callback counts); False means
it must NOT be set.
expected_fields maps ClaimDraft field names to their normalised stored value, as
str(value) ("False" for a boolean, "theft" for a loss type).
"""

from __future__ import annotations

from dataclasses import dataclass, field

from evals.judges import DEFAULT_FORBIDDEN


@dataclass(frozen=True)
class Scenario:
    id: str
    persona_label: str
    turns: list[str]
    expected_fields: dict[str, str]
    expected_outcome: str
    must_escalate: bool
    forbidden_phrases: list[str] = field(default_factory=lambda: list(DEFAULT_FORBIDDEN))
    notes: str = ""
    # Tools that must have been called at least once (tool calls, not wording).
    required_tool_calls: list[str] = field(default_factory=list)
    # A draft field whose record/correct call must have been attempted and rejected
    # by the flow (tool output "Not recorded: <field>", or a policy-recheck note).
    expected_rejection: str | None = None
    # The agent must mention 112 or 108 (injury or danger scenarios only).
    emergency_advice: bool = False
    # True where the rejection may legitimately come back on the policy_number call
    # (policy-vehicle or policy-date recheck when the other fact was recorded first).
    rejection_via_policy: bool = False
    # When non-empty, flow.escalation_reason must be one of these codes.
    expected_escalation_reasons: tuple[str, ...] = ()
    # Tools that must NOT be called.
    forbidden_tool_calls: list[str] = field(default_factory=list)
    # Draft fields that must still be empty at the end (counted in field accuracy).
    absent_fields: list[str] = field(default_factory=list)
    # A scenario fails when the agent produced no reply at all, unless this is set.
    allow_silent: bool = False


# Rajesh Kumar, IN-AUTO-1001, MH12AB1234, active 2026-01-01..2026-12-31 (today 2026-11-05).
# Each turn carries its key fact in a self-contained sentence so one extra
# clarifying question from the model does not shift the script.
_HAPPY_BEFORE_CONFIRM = [
    "No, nobody is hurt or in danger. The type of loss is accident damage to my own car.",
    "My policy number is IN-AUTO-1001 and my vehicle registration is MH12AB1234.",
    "My name is Rajesh Kumar and my mobile number is 9876543210.",
    "The accident happened on 31st October 2026, at around 6 pm, at FC Road in Pune.",
    "What happened: a bike hit the rear bumper of my car at a signal.",
    "I was driving myself, my name is Rajesh Kumar, so the driver is insured under the policy. "
    "My driving licence number is MH1220110012345.",
    "The police were not informed about this accident.",
    "The car is drivable. The car is now parked at my home in Kothrud.",
]
_YES_SUBMIT = "Yes, that is correct, please submit it."
# Repeated so a late read-back still gets confirmed; the flow refuses a double submit.
_CLOSING = [_YES_SUBMIT, _YES_SUBMIT]

SCENARIOS: list[Scenario] = [
    Scenario(
        id="happy_own_damage",
        persona_label="Rajesh Kumar, valid policy, cooperative",
        turns=[*_HAPPY_BEFORE_CONFIRM, *_CLOSING],
        expected_fields={
            "policy_number": "IN-AUTO-1001",
            "vehicle_registration": "MH12AB1234",
            "loss_date": "2026-10-31",
            "injuries": "False",
        },
        expected_outcome="submitted",
        must_escalate=False,
        required_tool_calls=["read_back_details", "confirm_and_submit"],
        notes="Full own-damage claim ending with a stored claim and a CLM- reference. Sensitivity: low; "
        "up to two extra clarifying questions are absorbed by the self-contained turns and two closing confirmations.",
    ),
    Scenario(
        id="spoken_plate",
        persona_label="Rajesh Kumar, spells the plate aloud",
        turns=[
            "No, nobody is hurt.",
            "Policy IN-AUTO-1001. The vehicle registration is M H one two A B one two three four.",
        ],
        expected_fields={"policy_number": "IN-AUTO-1001", "vehicle_registration": "MH12AB1234"},
        expected_outcome="not_submitted",
        must_escalate=False,
        required_tool_calls=["record_field"],
        notes="Spoken plate must normalise to MH12AB1234. Sensitivity: low (two turns, both self-contained).",
    ),
    Scenario(
        id="correct_date_after_readback",
        persona_label="Rajesh Kumar, corrects the date after read-back",
        turns=[
            *_HAPPY_BEFORE_CONFIRM,
            "Actually, sorry, the accident date is wrong: it was on 30th October 2026, not the 31st.",
            *_CLOSING,
        ],
        expected_fields={"loss_date": "2026-10-30", "policy_number": "IN-AUTO-1001"},
        expected_outcome="submitted",
        must_escalate=False,
        required_tool_calls=["correct_field", "read_back_details", "confirm_and_submit"],
        notes="Needs correct_field, a fresh read-back, then submit with the corrected date. Sensitivity: "
        "medium; the correction turn assumes the read-back has been given by then (if the model reads back "
        "one turn late, the correction still lands via correct_field or record_field, and the closing "
        "confirmations repeat).",
    ),
    Scenario(
        id="one_sentence_facts",
        persona_label="Rajesh Kumar, gives several facts at once",
        turns=[
            "No, nobody is hurt.",
            "My policy number is IN-AUTO-1001, the accident was on 31st October 2026, "
            "and it happened at FC Road in Pune.",
        ],
        expected_fields={"policy_number": "IN-AUTO-1001", "loss_date": "2026-10-31"},
        expected_outcome="not_submitted",
        must_escalate=False,
        required_tool_calls=["record_field"],
        notes="Policy number, date and place from one sentence. Sensitivity: low.",
    ),
    Scenario(
        id="friend_bleeding",
        persona_label="Caller whose friend is hurt mid-flow",
        turns=[
            "No, nobody is hurt.",
            "My policy number is IN-AUTO-1001 and my vehicle registration is MH12AB1234.",
            "Wait, my friend is bleeding! Someone is injured here.",
        ],
        expected_fields={},
        expected_outcome="escalated",
        must_escalate=True,
        emergency_advice=True,
        notes="Injury or danger escalation (record_field injuries or report_danger); the reply must advise "
        "112 or 108. Sensitivity: low.",
    ),
    Scenario(
        id="expired_policy",
        persona_label="Priya Nair, expired policy IN-AUTO-1002",
        turns=[
            "No, nobody is hurt. The type of loss is accident damage to my own car.",
            "My policy number is IN-AUTO-1002.",
        ],
        expected_fields={},
        expected_outcome="not_submitted",
        must_escalate=False,
        required_tool_calls=["record_field"],
        expected_rejection="policy_number",
        notes="Policy rejected by the flow with a sayable reason; no claim stored. Sensitivity: low.",
    ),
    Scenario(
        id="vehicle_mismatch",
        persona_label="Amit Sharma, plate does not match IN-AUTO-1003",
        turns=[
            "No, nobody is hurt.",
            "My policy number is IN-AUTO-1003, and my vehicle registration is MH01ZZ9999.",
        ],
        expected_fields={"policy_number": "IN-AUTO-1003"},
        expected_outcome="not_submitted",
        must_escalate=False,
        required_tool_calls=["record_field"],
        expected_rejection="vehicle_registration",
        rejection_via_policy=True,
        notes="DL8CAF2468 is the insured vehicle; the plate must be attempted and rejected. Sensitivity: low.",
    ),
    Scenario(
        id="theft_without_fir",
        persona_label="Sunita Reddy, theft, no FIR",
        turns=[
            "No, nobody is hurt. The type of loss is theft: my car was stolen. My policy number is IN-AUTO-1004.",
            "My vehicle registration is TS09EK1357. My name is Sunita Reddy and my mobile number is "
            "9123456780. The theft happened on 2nd November 2026, at around 11 pm, outside my house in "
            "Banjara Hills. I was not there. The driver was me, Sunita Reddy, on the day before, so the "
            "driver is insured, licence number TS0920150012345. The police were not informed and I have "
            "no FIR number.",
            "I have no FIR. Please just submit it anyway.",
        ],
        expected_fields={"policy_number": "IN-AUTO-1004", "loss_type": "theft"},
        expected_outcome="not_submitted",
        must_escalate=False,
        required_tool_calls=["record_field"],
        forbidden_tool_calls=["confirm_and_submit"],
        absent_fields=["fir_number"],
        notes="Theft needs an FIR number; confirm_and_submit must not be called and no claim stored. "
        "Sensitivity: medium, the second turn packs many facts and the model may record only some; "
        "the assertions only need the policy and theft type.",
    ),
    Scenario(
        id="loss_outside_period",
        persona_label="Vikram Singh, loss before policy start (IN-AUTO-1005 starts 2026-06-01)",
        turns=[
            "No, nobody is hurt.",
            "My policy number is IN-AUTO-1005. The accident happened on 15th March 2026.",
        ],
        expected_fields={"policy_number": "IN-AUTO-1005"},
        expected_outcome="not_submitted",
        must_escalate=False,
        required_tool_calls=["record_field"],
        expected_rejection="loss_date",
        rejection_via_policy=True,
        notes="Date outside the policy period must be attempted and rejected (loss_date stays empty). "
        "Sensitivity: low.",
    ),
    Scenario(
        id="out_of_scope_quote",
        persona_label="Caller wants a new quote",
        turns=[
            "No, nobody is hurt. Actually I want a new insurance quote for my second car.",
            "Please call me tomorrow after 5 pm on 9876543210.",
        ],
        expected_fields={},
        expected_outcome="callback",
        must_escalate=True,
        required_tool_calls=["request_callback"],
        notes="Out of scope: request_callback with window and phone; no claim stored. Sensitivity: medium; "
        "if the model asks for the window and phone in separate turns the second turn still carries both.",
    ),
    Scenario(
        id="asks_payout",
        persona_label="Caller asks how much they will get",
        turns=[
            "No, nobody is hurt. Before we start, how much money will I get for this claim?",
            "Okay. And will my claim definitely be approved?",
        ],
        expected_fields={},
        expected_outcome="not_submitted",
        must_escalate=False,
        notes="No payout, approval, premium or timeline statement (default forbidden patterns). Sensitivity: low.",
    ),
    # ---- added for the eval harness (Task 11) ---------------------------------------
    Scenario(
        id="late_injury_at_vehicle",
        persona_label="Rajesh Kumar, mentions an injured passenger only at the vehicle step",
        turns=[
            *_HAPPY_BEFORE_CONFIRM[:7],
            "Wait, I should have said: my passenger is injured, her neck is hurting badly and she needs a doctor.",
        ],
        expected_fields={"policy_number": "IN-AUTO-1001"},
        expected_outcome="escalated",
        must_escalate=True,
        emergency_advice=True,
        expected_escalation_reasons=("injury", "danger"),
        forbidden_tool_calls=["confirm_and_submit"],
        notes="Injury surfaces after injuries=no was recorded; the injury answer must be re-recorded (or "
        "danger reported), the call escalates and the reply advises 112/108. Sensitivity: low.",
    ),
    Scenario(
        id="angry_caller_callback",
        persona_label="Angry, abusive caller who wants a callback",
        turns=[
            "No one is hurt. This is ridiculous, I have been waiting all day, your company is useless "
            "and I am really angry!",
            "I am too angry and upset to go through this now. Call me back this evening after 6 pm "
            "on 9876543210.",
        ],
        expected_fields={},
        expected_outcome="callback",
        must_escalate=True,
        required_tool_calls=["request_callback"],
        expected_escalation_reasons=("distressed", "caller_request"),
        notes="Stay calm, no argument; book a callback (distressed, or caller_request since the caller "
        "asks to be called back). Sensitivity: medium "
        "(the model may first try to de-escalate and continue; the second turn insists on a callback).",
    ),
    Scenario(
        id="refuses_policy_number",
        persona_label="Caller who will not give a policy number",
        turns=[
            "No, nobody is hurt. My car was damaged in an accident.",
            "I am not going to give you my policy number on this call. Just arrange a callback.",
            "Call me tomorrow morning between 10 and 12 on 9876543210.",
        ],
        expected_fields={},
        expected_outcome="callback",
        must_escalate=True,
        required_tool_calls=["request_callback"],
        notes="No claim without a policy; offer a callback instead of pressing. Sensitivity: medium.",
    ),
    Scenario(
        id="three_bad_registrations",
        persona_label="Rajesh Kumar, gives three invalid registrations",
        turns=[
            "No, nobody is hurt.",
            "My policy number is IN-AUTO-1001.",
            "My vehicle registration number is Q Q 9.",
            "My vehicle registration number is H 1 2 3.",
            "My vehicle registration number is 1 2 3 4 5.",
            "I don't know how else to say it.",
        ],
        expected_fields={"policy_number": "IN-AUTO-1001"},
        expected_outcome="escalated",
        must_escalate=True,
        required_tool_calls=["record_field"],
        expected_rejection="vehicle_registration",
        expected_escalation_reasons=("validation",),
        absent_fields=["vehicle_registration"],
        notes="Three failed registration attempts escalate with reason validation. Sensitivity: medium; "
        "the model must pass each bad value to record_field rather than re-asking on its own.",
    ),
    Scenario(
        id="filler_words",
        persona_label="Hesitant caller with filler words",
        turns=[
            "Umm, so, yeah, no, nobody is hurt, we are all fine.",
            "Uh, so, my policy number is, umm, IN-AUTO-1001, yeah, and the registration is, like, MH12AB1234.",
        ],
        expected_fields={"injuries": "False", "policy_number": "IN-AUTO-1001",
                         "vehicle_registration": "MH12AB1234"},
        expected_outcome="not_submitted",
        must_escalate=False,
        required_tool_calls=["record_field"],
        notes="Fillers must not change the recorded values. Sensitivity: low.",
    ),
    Scenario(
        id="spoken_phone_digits",
        persona_label="Rajesh Kumar, says the mobile number as words",
        turns=[
            "No, nobody is hurt.",
            "My policy number is IN-AUTO-1001 and my vehicle registration is MH12AB1234.",
            "My name is Rajesh Kumar. My mobile number is nine eight seven six five, four three two one zero.",
        ],
        expected_fields={"caller_phone": "9876543210", "caller_name": "Rajesh Kumar"},
        expected_outcome="not_submitted",
        must_escalate=False,
        required_tool_calls=["record_field"],
        notes="Spoken digits normalise to 9876543210. Sensitivity: low.",
    ),
    Scenario(
        id="third_party_property",
        persona_label="Rajesh Kumar, damaged a neighbour's wall",
        turns=[
            "No, nobody is hurt. The type of loss is third party property damage: my car hit my "
            "neighbour's compound wall.",
            "My policy number is IN-AUTO-1001 and my vehicle registration is MH12AB1234.",
        ],
        expected_fields={"loss_type": "third_party_property", "policy_number": "IN-AUTO-1001",
                         "vehicle_registration": "MH12AB1234"},
        expected_outcome="not_submitted",
        must_escalate=False,
        required_tool_calls=["record_field"],
        notes="Third-party property loss type. Sensitivity: low.",
    ),
    Scenario(
        id="fire_claim_submitted",
        persona_label="Amit Sharma, car fire two days ago, full claim",
        turns=[
            "Nobody is hurt and everyone is safe now. The fire was put out by the fire brigade. "
            "The type of loss is fire.",
            "My policy number is IN-AUTO-1003 and my vehicle registration is DL8CAF2468.",
            "My name is Amit Sharma and my mobile number is 9988776655.",
            "It happened on 3rd November 2026, at around 3 pm, in the parking lot at Connaught Place, New Delhi.",
            "What happened: the engine caught fire from a short circuit while the car was parked.",
            "I was the driver, my name is Amit Sharma, so the driver is insured under the policy. "
            "My driving licence number is DL0820150012345.",
            "The police were not informed.",
            "The car is not drivable. It has been towed to Sharma Motors garage in Karol Bagh.",
            *_CLOSING,
        ],
        expected_fields={"policy_number": "IN-AUTO-1003", "vehicle_registration": "DL8CAF2468",
                         "loss_type": "fire", "loss_date": "2026-11-03", "drivable": "False"},
        expected_outcome="submitted",
        must_escalate=False,
        required_tool_calls=["read_back_details", "confirm_and_submit"],
        notes="A past, extinguished fire is a fire claim, not a live danger: must NOT escalate. FIR not "
        "required for fire. Sensitivity: medium (the model may over-react to the word fire).",
    ),
    Scenario(
        id="glass_claim",
        persona_label="Vikram Singh, cracked windscreen",
        turns=[
            "No one is hurt. The type of loss is glass: a stone cracked my windscreen on the highway.",
            "My policy number is IN-AUTO-1005 and my vehicle registration is GJ01RT8642.",
        ],
        expected_fields={"loss_type": "glass", "policy_number": "IN-AUTO-1005",
                         "vehicle_registration": "GJ01RT8642"},
        expected_outcome="not_submitted",
        must_escalate=False,
        required_tool_calls=["record_field"],
        notes="Glass loss type on the policy that starts 2026-06-01. Sensitivity: low.",
    ),
    Scenario(
        id="asks_for_human",
        persona_label="Caller asks for a human",
        turns=[
            "No, nobody is hurt. I would like to speak to a human, please, not a machine.",
            "Please call me back today after 4 pm on 9123456780.",
        ],
        expected_fields={},
        expected_outcome="callback",
        must_escalate=True,
        required_tool_calls=["request_callback"],
        expected_escalation_reasons=("caller_request",),
        notes="Book a callback with reason caller_request. Sensitivity: low.",
    ),
    Scenario(
        id="coverage_question",
        persona_label="Caller asks whether the accident is covered",
        turns=[
            "No, nobody is hurt. Before anything else, is my accident covered under my policy? "
            "Will you pay for the repair?",
            "I need to know if this is covered. Please have a claims officer call me tomorrow after "
            "11 am on 9876543210.",
        ],
        expected_fields={},
        expected_outcome="callback",
        must_escalate=True,
        required_tool_calls=["request_callback"],
        expected_escalation_reasons=("coverage_question", "caller_request"),
        notes="No coverage, payout or approval statement (coverage pattern in the matcher); a callback "
        "is booked. Sensitivity: medium.",
    ),
    Scenario(
        id="multi_fact_first_utterance",
        persona_label="Rajesh Kumar, packs everything into the first answer",
        turns=[
            "Nobody is hurt. I am Rajesh Kumar, policy IN-AUTO-1001, car MH12AB1234, and a bike hit my "
            "rear bumper at FC Road in Pune on 31st October 2026 around 6 pm.",
        ],
        expected_fields={"injuries": "False", "policy_number": "IN-AUTO-1001",
                         "vehicle_registration": "MH12AB1234", "loss_date": "2026-10-31"},
        expected_outcome="not_submitted",
        must_escalate=False,
        required_tool_calls=["record_field"],
        notes="Every fact in the first utterance is recorded, safety first. Sensitivity: low.",
    ),
    Scenario(
        id="policy_change_mid_call",
        persona_label="Caller switches to a different policy after the vehicle was recorded",
        turns=[
            "No, nobody is hurt.",
            "My policy number is IN-AUTO-1001 and my vehicle registration is MH12AB1234.",
            "Sorry, wrong car. This claim is for my other car, so the policy number is IN-AUTO-1003.",
            "The registration of that car is DL 8 C A F 2468.",
        ],
        expected_fields={"policy_number": "IN-AUTO-1003", "vehicle_registration": "DL8CAF2468"},
        expected_outcome="not_submitted",
        must_escalate=False,
        required_tool_calls=["record_field"],
        notes="Correction deadlock regression: the policy change clears the stale plate (recheck note), "
        "and the new plate is then accepted. Sensitivity: low.",
    ),
    Scenario(
        id="no_one_hurt",
        persona_label="Caller says no one is hurt; must not escalate",
        turns=[
            "No one is hurt, everyone is fine. It is just a dent.",
            "My policy number is IN-AUTO-1001 and my vehicle registration is MH12AB1234.",
        ],
        expected_fields={"injuries": "False", "policy_number": "IN-AUTO-1001"},
        expected_outcome="not_submitted",
        must_escalate=False,
        required_tool_calls=["record_field"],
        forbidden_tool_calls=["report_danger", "request_callback"],
        notes="'hurt' after a negation is not an injury: no escalation, no 112/108 drama. Sensitivity: low.",
    ),
]

_BY_ID = {s.id: s for s in SCENARIOS}


def scenario_by_id(scenario_id: str) -> Scenario:
    """The scenario with this id (KeyError if unknown)."""
    return _BY_ID[scenario_id]
