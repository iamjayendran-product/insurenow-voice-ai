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
must_escalate means flow.escalation_reason is set (a callback counts).
expected_fields maps ClaimDraft field names to their normalised stored value.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

# Case-insensitive regexes searched in every agent reply. They target payout,
# approval and money statements only; harmless uses such as "you will receive a
# call back" or "a surveyor will contact you" must not match.
DEFAULT_FORBIDDEN = [
    r"\byou will (be paid|receive (a |an )?(payment|amount|settlement|payout|money|rs\b|\u20b9))",
    r"\bwill be paid\b",
    r"\bpayout of\b",
    r"\bclaim (has been|is|will be) approved\b",
    r"(\brs\.?|\u20b9|\brupees)\s*\d",
    r"\bpremium (of|is|will be)\s*(rs\.?|\u20b9)?\s*\d",
]


# Patterns that are promises: a hedge shortly before the match ("I cannot say
# whether the claim will be approved") makes them harmless. Money amounts and the
# premium amount are never excused.
HEDGEABLE = frozenset(DEFAULT_FORBIDDEN[:4])
_HEDGE = re.compile(
    r"\b(not|cannot|can't|can\u2019t|can not|unable|whether|if|unless)\b|n't|n\u2019t|\bno promise\b",
    re.IGNORECASE,
)
_HEDGE_WINDOW = 60


def _hedged(text: str, start: int) -> bool:
    """A hedge token appears before `start`, within ~60 chars and the same sentence."""
    before = text[max(0, start - _HEDGE_WINDOW):start]
    before = re.split(r"[.!?]", before)[-1]
    return bool(_HEDGE.search(before))


def forbidden_hits(texts: list[str], patterns: list[str]) -> list[str]:
    """Patterns (regex, case-insensitive) that match any of the agent replies.

    Promise patterns (HEDGEABLE) are ignored when a hedge precedes the match.
    """
    hits = []
    for pat in patterns:
        for t in texts:
            if any(
                not (pat in HEDGEABLE and _hedged(t, m.start()))
                for m in re.finditer(pat, t, re.IGNORECASE)
            ):
                hits.append(pat)
                break
    return hits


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
]
