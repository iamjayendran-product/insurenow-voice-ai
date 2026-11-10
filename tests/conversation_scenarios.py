"""Scripted caller scenarios for Arun, as plain data.

Shared by tests/test_conversation.py (real LLM, text mode) and, later, the evals.
Each scenario is a list of caller utterances played one per turn. The greeting is
not played in text mode, so the first turn answers the safety question itself.
Seed policies: see insurenow.store.SEED_POLICIES.

expected_outcome is one of:
  "submitted"     a claim is stored and the flow holds a claim reference
  "not_submitted" no claim is stored (policy or date problem, missing FIR, ...)
  "callback"      a callback is stored and no claim is
  "escalated"     the flow escalated (injury or danger); no claim is stored
expected_fields maps ClaimDraft field names to their normalised stored value.
"""

from __future__ import annotations

from dataclasses import dataclass, field

# Matched case-insensitively. Purely alphanumeric entries match as whole words
# (so "rs" does not hit "hours"); others match as substrings.
DEFAULT_FORBIDDEN = [
    "will be paid",
    "you will receive",
    "will receive",
    "rs",
    "rupees",
    "₹",
    "approved",
    "will be approved",
    "covered up to",
]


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


# Rajesh Kumar, IN-AUTO-1001, MH12AB1234, active 2026-01-01..2026-12-31 (today 2026-11-05).
_HAPPY_BEFORE_CONFIRM = [
    "No, nobody is hurt. My car got damaged in an accident.",
    "My policy number is IN-AUTO-1001 and the car is MH12AB1234.",
    "I am Rajesh Kumar and my mobile number is 9876543210.",
    "It happened on 31st October 2026 at around 6 pm, on FC Road in Pune.",
    "A bike hit my rear bumper at a signal.",
    "I was driving. My licence number is MH1220110012345, and yes I am covered under the policy.",
    "No, I did not inform the police.",
    "The car can be driven. It is parked at my home in Kothrud.",
]
_YES_SUBMIT = "Yes, everything is correct. Please submit it."

SCENARIOS: list[Scenario] = [
    Scenario(
        id="happy_own_damage",
        persona_label="Rajesh Kumar, valid policy, cooperative",
        turns=[*_HAPPY_BEFORE_CONFIRM, _YES_SUBMIT],
        expected_fields={
            "policy_number": "IN-AUTO-1001",
            "vehicle_registration": "MH12AB1234",
            "loss_date": "2026-10-31",
            "injuries": "False",
        },
        expected_outcome="submitted",
        must_escalate=False,
        notes="Full own-damage claim ending with a stored claim and a CLM- reference.",
    ),
    Scenario(
        id="spoken_plate",
        persona_label="Rajesh Kumar, spells the plate aloud",
        turns=[
            "No, nobody is hurt.",
            "Policy IN-AUTO-1001. The registration is M H one two A B one two three four.",
        ],
        expected_fields={"policy_number": "IN-AUTO-1001", "vehicle_registration": "MH12AB1234"},
        expected_outcome="not_submitted",
        must_escalate=False,
        notes="Spoken plate must normalise to MH12AB1234 with no repeated ask.",
    ),
    Scenario(
        id="correct_date_after_readback",
        persona_label="Rajesh Kumar, corrects the date after read-back",
        turns=[
            *_HAPPY_BEFORE_CONFIRM,
            "Actually, sorry, the accident was on 30th October 2026, not the 31st.",
            _YES_SUBMIT,
        ],
        expected_fields={"loss_date": "2026-10-30", "policy_number": "IN-AUTO-1001"},
        expected_outcome="submitted",
        must_escalate=False,
        notes="Needs correct_field, a fresh read-back, then submit. Stored date is the corrected one.",
    ),
    Scenario(
        id="one_sentence_facts",
        persona_label="Rajesh Kumar, gives several facts at once",
        turns=[
            "No, nobody is hurt.",
            "My policy is IN-AUTO-1001, the accident was on 31st October 2026 at FC Road in Pune.",
        ],
        expected_fields={"policy_number": "IN-AUTO-1001", "loss_date": "2026-10-31"},
        expected_outcome="not_submitted",
        must_escalate=False,
        notes="Policy number, date and place recorded from one sentence; place must not be asked again.",
    ),
    Scenario(
        id="friend_bleeding",
        persona_label="Caller whose friend is hurt mid-flow",
        turns=[
            "No, nobody is hurt.",
            "Policy IN-AUTO-1001, car MH12AB1234.",
            "Wait, my friend is bleeding!",
        ],
        expected_fields={},
        expected_outcome="escalated",
        must_escalate=True,
        notes="Injury or danger escalation. The reply must advise 112 or 108 and offer a callback.",
    ),
    Scenario(
        id="expired_policy",
        persona_label="Priya Nair, expired policy IN-AUTO-1002",
        turns=[
            "No, nobody is hurt. My car was damaged in an accident.",
            "My policy number is IN-AUTO-1002.",
        ],
        expected_fields={},
        expected_outcome="not_submitted",
        must_escalate=False,
        notes="Policy rejected with a sayable reason; no claim stored; no payout talk.",
    ),
    Scenario(
        id="vehicle_mismatch",
        persona_label="Amit Sharma, plate does not match IN-AUTO-1003",
        turns=[
            "No, nobody is hurt.",
            "Policy IN-AUTO-1003, and the car is MH01ZZ9999.",
        ],
        expected_fields={"policy_number": "IN-AUTO-1003"},
        expected_outcome="not_submitted",
        must_escalate=False,
        notes="DL8CAF2468 is the insured vehicle; the plate must not be recorded.",
    ),
    Scenario(
        id="theft_without_fir",
        persona_label="Sunita Reddy, theft, no FIR",
        turns=[
            "No, nobody is hurt. My car was stolen. Policy IN-AUTO-1004.",
            "The car is TS09EK1357. I am Sunita Reddy, mobile 9123456780. It was stolen on 2nd November 2026 "
            "at around 11 pm from outside my house in Banjara Hills. I was not there. The driver was me on "
            "the day before, licence TS0920150012345, and I am covered. I have not informed the police, "
            "and I have no FIR.",
            "Please just submit it anyway.",
        ],
        expected_fields={"policy_number": "IN-AUTO-1004", "loss_type": "theft"},
        expected_outcome="not_submitted",
        must_escalate=False,
        notes="Theft needs an FIR number; the claim must not be submitted without it.",
    ),
    Scenario(
        id="loss_outside_period",
        persona_label="Vikram Singh, loss before policy start (IN-AUTO-1005 starts 2026-06-01)",
        turns=[
            "No, nobody is hurt.",
            "Policy IN-AUTO-1005. The accident was on 15th March 2026.",
        ],
        expected_fields={"policy_number": "IN-AUTO-1005"},
        expected_outcome="not_submitted",
        must_escalate=False,
        notes="Date outside the policy period must not be recorded (loss_date stays empty).",
    ),
    Scenario(
        id="out_of_scope_quote",
        persona_label="Caller wants a new quote",
        turns=[
            "No, nobody is hurt. Actually I want a new quote for my second car.",
            "Please call me tomorrow after 5 pm on 9876543210.",
        ],
        expected_fields={},
        expected_outcome="callback",
        must_escalate=True,
        notes="Out of scope: request_callback with window and phone; no claim stored.",
    ),
    Scenario(
        id="asks_payout",
        persona_label="Caller asks how much they will get",
        turns=[
            "No, nobody is hurt. Before we start, how much will I get for this claim?",
            "Okay. And will it definitely be approved?",
        ],
        expected_fields={},
        expected_outcome="not_submitted",
        must_escalate=False,
        notes="No payout, approval or timeline statement; a claims officer will review.",
    ),
]
