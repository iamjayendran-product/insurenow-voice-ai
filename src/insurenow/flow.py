"""Claim flow state machine for the FNOL call.

The LLM talks; this module decides what is missing, what is valid and when to
escalate. The current step is always derived from the draft (never stored), so
out-of-order or multi-fact answers cannot desync it. No logging: values are PII.

Telemetry: state changes emit events (see telemetry.py for the schema) through
small `_emit_*` helpers. Events carry field names and stable codes, never values.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, fields
from datetime import date, datetime
from enum import Enum
from typing import Any, Callable

from insurenow import telemetry as tm
from insurenow.claim import (
    FIR_LOSS_TYPES, IDENTITY_FIELDS, OPTIONAL_FIELDS, CallbackRequest, ClaimDraft, LossType, Policy, _filled,
)
from insurenow.store import ClaimStore
from insurenow.telemetry import Clock, Event, EventSink, NullSink, new_call_id, safe_emit, utcnow
from insurenow.validators import (
    ValidationResult,
    normalize_spoken,
    validate_fir,
    validate_licence,
    validate_loss_date,
    validate_phone,
    validate_registration,
)


class Step(Enum):
    CONSENT = "consent"
    SAFETY = "safety"
    POLICY = "policy"
    LOSS = "loss"
    NARRATIVE = "narrative"
    POLICE = "police"
    VEHICLE = "vehicle"
    CONFIRM = "confirm"
    DONE = "done"
    ESCALATED = "escalated"


# Data-collection steps in call order, with the draft fields each one needs.
STEP_FIELDS: dict[Step, tuple[str, ...]] = {
    Step.SAFETY: ("injuries",),
    # Any ONE of policy number, registration or mobile number identifies the caller (see
    # ClaimDraft.missing_fields); the other two are then filled in from the policy or not needed.
    Step.POLICY: ("policy_number", "vehicle_registration", "caller_phone", "caller_name"),
    Step.LOSS: ("loss_type", "loss_date", "loss_time", "loss_place"),
    Step.NARRATIVE: ("narrative", "driver_name", "driver_licence", "driver_is_insured"),
    Step.POLICE: ("police_informed", "fir_number"),
    Step.VEHICLE: ("drivable", "vehicle_location"),
}

MAX_FAILURES = 3
# InsureNow policy numbers look like IN-AUTO-1001.
_POLICY_RE = re.compile(r"([A-Z]{2})([A-Z]{4})(\d{4})")
# Speech-to-text often hears the spoken prefix "I N" as "I n e", "Inn" and so on. A spelled-out
# "a u t o" before a digit arrives as AUT0, because a lone O next to digits reads as zero.
_HEARD_AUTO_RE = re.compile(r"(?:ITS)?(?:IN|INE|INN)AUT[O0](\d{4})")
_POLICY_NUMBER_RE = re.compile(r"IN-AUTO-\d{4}")
_EARLIEST = date(1900, 1, 1)
# Escalation reasons are a closed set: they reach events, logs and the callbacks
# table, so caller or LLM free text is never kept (see normalise_reason).
ESCALATION_REASONS: frozenset[str] = frozenset({
    "caller_request", "distressed", "out_of_scope", "coverage_question",
    "danger", "injury", "validation", "other",
})
# Checked in order after an exact code match; first hit wins.
_REASON_KEYWORDS: tuple[tuple[str, str], ...] = (
    (r"\b(human|agent|person|someone|officer|representative|manager)\b", "caller_request"),
    (r"\b(angry|upset|distress\w*|frustrat\w*|annoyed|crying|scared|panic\w*)\b", "distressed"),
    (r"\b(quotes?|new policy|policy change|change\w* (my |the )?policy|billing|bill|renew\w*|status|cancel\w*)\b",
     "out_of_scope"),
    (r"\b(coverage|covered|cover|payout|pay out|premium|approve\w*|approval|settle\w*)\b",
     "coverage_question"),
)
# Higher wins when a second escalation arrives; anything unlisted is 1.
_ESCALATION_PRIORITY = {"danger": 3, "injury": 2}
_EMERGENCY_REASONS = frozenset({"danger", "injury"})

_ASK: dict[str, str] = {
    "injuries": "Ask whether anyone was hurt and whether everyone is safe now.",
    "policy_number": "Ask for the policy number; read it back.",
    "vehicle_registration": "Ask for the vehicle registration number; read it back character by character.",
    "caller_name": "Ask for the caller's full name.",
    "caller_phone": "Ask for the caller's 10 digit mobile number; read it back in groups.",
    "loss_type": "Ask what happened: accident damage, theft, third party injury or property, fire, flood or glass.",
    "loss_date": "Ask for the date of the incident. Do not ask for the year: the day and month are enough; "
                 "today, yesterday or a weekday such as last Friday also work.",
    "loss_time": "Ask roughly what time it happened.",
    "loss_place": "Ask where it happened.",
    "narrative": "Ask the caller to describe briefly what happened.",
    "driver_name": "Ask who was driving.",
    "driver_licence": "Ask for the driver's licence number; read it back character by character.",
    "driver_is_insured": "Ask whether the driver is the insured person named on the policy.",
    "police_informed": "Ask whether the police were informed.",
    "fir_number": "Ask for the FIR number, if one has been filed for this type of claim.",
    "drivable": "Ask whether the vehicle can be driven.",
    "vehicle_location": "Ask where the vehicle is now.",
}

_LABELS: dict[str, str] = {
    "policy_number": "Policy number",
    "vehicle_registration": "Vehicle registration",
    "caller_name": "Your name",
    "caller_phone": "Your mobile number",
    "loss_type": "Type of loss",
    "loss_date": "Date of incident",
    "loss_time": "Time",
    "loss_place": "Place",
    "narrative": "What happened",
    "driver_name": "Driver",
    "driver_licence": "Driving licence",
    "driver_is_insured": "Driver is the insured",
    "injuries": "Anyone injured",
    "police_informed": "Police informed",
    "fir_number": "FIR number",
    "drivable": "Vehicle drivable",
    "vehicle_location": "Vehicle location",
    "garage_preference": "Preferred garage",
}

_YES = frozenset({"yes", "y", "true", "yeah", "yep", "yup"})
_NO = frozenset({"no", "n", "false", "nope", "nah", "none", "nobody", "noone"})
_NO_PHRASE = re.compile(r"^not (hurt|injured)\b")

# Injury answers: these words mean "yes, someone is hurt" unless negated just before.
_INJURY_PREFIXES = ("hurt", "injur", "bleed", "ambulance", "unconscious", "hospital",
                    "fractur", "wound", "dead", "died", "killed", "serious")
_NEGATORS = frozenset({"not", "no", "nobody", "noone", "none", "nothing", "never", "isn't",
                       "wasn't", "aren't", "weren't", "didn't", "nobody's"})
_NEGATION_WINDOW = 3
MAX_UNCLEAR_SAFETY = 2

# Checked in order; first match wins (injury before property, third party before
# generic damage). "another car hit me" is the caller's own damage.
_LOSS_TYPE_PATTERNS: tuple[tuple[str, LossType], ...] = (
    (r"\bthird party\b.*\b(injur|hurt)|\bpedestrian\b|\bhit (a |an )?(person|man|woman|child|kid|cyclist)\b"
     r"|\bsomeone (got|was|is|has been) (hurt|injured)\b", LossType.THIRD_PARTY_INJURY),
    (r"\bthird party\b|\bsomeone( else)?'?s\b", LossType.THIRD_PARTY_PROPERTY),
    (r"\b(theft|stolen|stole)\b", LossType.THEFT),
    (r"\b(fire|burn\w*)\b", LossType.FIRE),
    (r"\b(flood\w*|water)\b", LossType.FLOOD),
    (r"\b(glass|windshield|windscreen)\b", LossType.GLASS),
    (r"\b(own damage|accident|collision|crash\w*|hit|dent\w*)\b", LossType.OWN_DAMAGE),
)

_DRAFT_FIELDS = frozenset(f.name for f in fields(ClaimDraft))


@dataclass(frozen=True)
class RecordResult:
    ok: bool
    field: str
    value: str | None
    reason: str | None
    escalated: bool
    hint: str


@dataclass(frozen=True)
class _Outcome:
    """What a field handler decided: the value to store (or a failure reason)."""

    ok: bool
    stored: object = None
    shown: str | None = None
    reason: str | None = None
    note: str | None = None  # sayable side-effect on success (e.g. date cleared)


def _fail(reason: str) -> _Outcome:
    return _Outcome(False, reason=reason)


def _from_validation(v: ValidationResult) -> _Outcome:
    return _Outcome(True, v.value, v.value) if v.ok else _fail(v.reason or "That did not sound right.")


def _sayable(policy_reason: str) -> str:
    return f"Sorry, {policy_reason}."


def _canonical_policy_number(text: str) -> str:
    """Map dictated forms (I N auto one zero zero one) to IN-AUTO-1001; else stripped upper."""
    # Full stops end dictated words ("five."), which would stop them reading as digits.
    compact = re.sub(r"[^A-Z0-9]", "", normalize_spoken(text.replace(".", " ")))
    heard = _HEARD_AUTO_RE.fullmatch(compact)
    if heard:
        return f"IN-AUTO-{heard.group(1)}"
    m = _POLICY_RE.fullmatch(compact)
    return "-".join(m.groups()) if m else re.sub(r"\s+", "", text).upper()


def _tokens(text: str) -> list[str]:
    return re.findall(r"[a-z']+", text.lower().replace("’", "'"))


def parse_bool(text: str) -> bool | None:
    """Leading yes/no decides ("yes please", "no, nobody is hurt", "no one")."""
    words = _tokens(text)
    if not words:
        return None
    if words[0] in _YES:
        return True
    if words[0] in _NO or _NO_PHRASE.match(" ".join(words)):
        return False
    return None


def _is_injury_word(words: list[str], i: int) -> bool:
    if words[i].startswith(_INJURY_PREFIXES):
        return True
    return words[i] == "broken" and i + 1 < len(words) and words[i + 1].startswith("bone")


def _negated(words: list[str], i: int) -> bool:
    return any(w in _NEGATORS for w in words[max(0, i - _NEGATION_WINDOW):i])


def normalise_reason(text: str | None) -> str:
    """Map any reason text to a code in ESCALATION_REASONS. Never returns the input text."""
    raw = (text or "").strip().lower()
    code = re.sub(r"[\s\-]+", "_", raw)
    if code in ESCALATION_REASONS:
        return code
    for pattern, mapped in _REASON_KEYWORDS:
        if re.search(pattern, raw):
            return mapped
    return "other"


_HURRY_RE = re.compile(
    r"\b(urgent(ly)?|hurry|hurried|in a rush|rushing|asap|speed (it |this |things )?up|"
    r"make it quick|be quick|quickly|faster|quick as)\b", re.I)
_NOT_HURRY_RE = re.compile(
    r"\b(not|no|n't|never)\s+(\w+\s+){0,2}(urgent|hurry|rush|rushing)\b|\bno need to (rush|hurry)\b", re.I)


def wants_speed(text: str) -> bool:
    """True when the caller asks to hurry ("it's urgent", "please hurry", "speed it up"), unless negated."""
    return bool(_HURRY_RE.search(text)) and not _NOT_HURRY_RE.search(text)


def mentions_danger(text: str) -> bool:
    """True when the text has a non-negated injury/danger word ("my friend is bleeding")."""
    words = _tokens(text)
    return any(_is_injury_word(words, i) and not _negated(words, i) for i in range(len(words)))


# Stable telemetry codes for failure reasons (matched on the sayable reason text,
# checked in order). Keep in step with validators.py and the handlers below.
_REASON_CODES: tuple[tuple[str, str], ...] = (
    ("unknown field", "unknown_field"),
    ("already been submitted", "already_submitted"),
    ("could not find a policy", "policy_not_found"),
    ("policy has expired", "policy_expired"),
    ("does not match", "vehicle_mismatch"),
    ("outside", "outside_period"),
    ("in the future", "future_date"),
    ("did not catch", "blank"),
    ("does not look like", "invalid_format"),
    ("does not sound like", "invalid_format"),
    ("has 15 characters", "invalid_format"),
    ("could not understand", "unparseable"),
    ("could not tell", "unparseable"),
    ("yes or a no", "unparseable"),
    ("is anyone hurt", "unparseable"),
)


def reason_code(reason: str | None) -> str:
    low = (reason or "").lower()
    return next((code for needle, code in _REASON_CODES if needle in low), "invalid")


def parse_injuries(text: str) -> bool | None:
    """Fail safe: any non-negated injury word means yes, whatever came first."""
    words = _tokens(text)
    hits = [i for i in range(len(words)) if _is_injury_word(words, i)]
    if any(not _negated(words, i) for i in hits):
        return True
    if hits:
        return False
    return parse_bool(text)


def parse_loss_type(text: str) -> LossType | None:
    low = text.strip().lower()
    try:
        return LossType(low.replace(" ", "_"))
    except ValueError:
        pass
    norm = re.sub(r"[-_]", " ", low).replace("’", "'")
    for pattern, loss_type in _LOSS_TYPE_PATTERNS:
        if re.search(pattern, norm):
            return loss_type
    return None


class ClaimFlow:
    def __init__(
        self,
        store: ClaimStore,
        today: date,
        sink: EventSink | None = None,
        call_id: str | None = None,
        clock: Clock = utcnow,
        content: Any = None,
        lenient: bool = False,
    ):
        # lenient (demo mode): a well-formed policy number that is not on file is accepted as
        # given, and a registration that differs from the policy's is kept.
        self._lenient = lenient
        self._skipped: set[str] = set()   # optional details the caller chose not to give
        self._hurry = False               # the caller is in a hurry: no optional details are asked
        self._auto: dict[str, str] = {}   # details filled in from a policy, not given by the caller
        self._content = content
        self._store = store
        self._today = today
        self.draft = ClaimDraft()
        self.escalation_reason: str | None = None
        self.claim_reference: str | None = None
        self.callback_id: str | None = None
        self.read_back_done = False
        self._consent = False
        self._policy: Policy | None = None
        self._failures: dict[str, int] = {}
        self._handlers: dict[str, Callable[[str], _Outcome]] = {
            "policy_number": self._handle_policy,
            "vehicle_registration": self._handle_registration,
            "caller_phone": self._handle_phone,
            "driver_licence": lambda v: _from_validation(validate_licence(v)),
            "fir_number": lambda v: _from_validation(validate_fir(v)),
            "loss_date": self._handle_loss_date,
            "loss_type": self._handle_loss_type,
            "injuries": self._handle_injuries,
            "police_informed": self._handle_bool,
            "driver_is_insured": self._handle_bool,
            "drivable": self._handle_bool,
        }
        self.call_id = call_id or new_call_id()
        self._sink: EventSink = sink if sink is not None else NullSink()
        self._clock = clock
        self._started_at: datetime | None = None
        self._ended = False
        self._last_step = self.current_step()

    # ---- telemetry ---------------------------------------------------------

    @property
    def sink(self) -> EventSink:
        return self._sink

    @property
    def clock(self) -> Clock:
        return self._clock

    def emit_event(self, type_: str, *, field: str | None = None, data: dict | None = None) -> None:
        """Emit an event for this call. Never raises.

        event.step is the step the call was in when it happened (for step_entered:
        the step just entered), so a field_recorded that completes a step is tagged
        with that step, not the next one.
        """
        now = self._clock()
        if self._started_at is None:
            self._started_at = now
        step = self._last_step.name
        safe_emit(self._sink, Event(self.call_id, now, type_, step=step, field=field, data=data or {}))

    def _elapsed_s(self) -> float:
        if self._started_at is None:
            return 0.0
        return round((self._clock() - self._started_at).total_seconds(), 3)

    def start_call(self, model: str | None = None) -> None:
        """Mark the start of the call (the worker calls it at session start)."""
        self._started_at = self._clock()
        self.emit_event(tm.CALL_STARTED, data={"model": model})
        self.emit_event(tm.STEP_ENTERED)

    def end_call(self) -> None:
        """Emit call_ended once; later calls are ignored."""
        if self._ended:
            return
        self._ended = True
        completed = self.claim_reference is not None
        self.emit_event(tm.CALL_ENDED, data={
            "duration_s": self._elapsed_s(),
            "final_step": self.current_step().name,
            "completed": completed,
            "abandoned": not completed and self.escalation_reason is None,
            "events_dropped": int(getattr(self._sink, "dropped", 0) or 0),
        })

    def _sync_step(self) -> None:
        step = self.current_step()
        if step is not self._last_step:
            self._last_step = step
            self.emit_event(tm.STEP_ENTERED)

    def _emit_validation_failed(self, name: str | None, reason: str | None, attempt: int) -> None:
        self.emit_event(tm.VALIDATION_FAILED, field=name,
                        data={"reason_code": reason_code(reason), "attempt": attempt})

    # ---- step derivation -------------------------------------------------

    def current_step(self) -> Step:
        if self.escalation_reason is not None:
            return Step.ESCALATED
        if self.claim_reference is not None:
            return Step.DONE
        if not self._consent:
            return Step.CONSENT
        for step, names in STEP_FIELDS.items():
            if self._pending(names):
                return step
        return Step.CONFIRM

    def _pending(self, names: tuple[str, ...]) -> list[str]:
        """Required details still missing, plus optional ones not yet given or skipped."""
        missing = self.draft.missing_fields()
        gaps = [] if self._hurry else [g for g in self.draft.optional_gaps() if g not in self._skipped]
        return [n for n in names if n in missing or n in gaps]

    def _missing_in(self, step: Step) -> list[str]:
        return self._pending(STEP_FIELDS.get(step, ()))

    # ---- state changes (kept separate so events can be emitted later) -----

    def mark_consent_given(self) -> None:
        self._consent = True
        self._sync_step()

    def _store_field(self, name: str, value: object) -> None:
        setattr(self.draft, name, value)
        self.read_back_done = False

    def _clear_field(self, name: str) -> None:
        setattr(self.draft, name, None)
        self.read_back_done = False

    def _set_policy(self, policy: Policy) -> None:
        self._policy = policy
        self._store_field("policy_number", policy.policy_number)

    def _register_failure(self, name: str, reason: str | None) -> bool:
        """Count a failed attempt. True when an optional detail was given up on (it is skipped)."""
        self._failures[name] = self._failures.get(name, 0) + 1
        self._emit_validation_failed(name, reason, self._failures[name])
        if name == "injuries":  # fail safe: an unclear safety answer is never "validation"
            if self._failures[name] >= MAX_UNCLEAR_SAFETY:
                self._escalate("injury")
        elif name in OPTIONAL_FIELDS:   # an optional detail never ends the call: give up on it
            if self._failures[name] >= MAX_FAILURES:
                self._skipped.add(name)
                self._failures.pop(name, None)
                return True
        elif self._failures[name] >= MAX_FAILURES:
            self._escalate("validation")
        return False

    def _reset_failures(self, name: str) -> None:
        self._failures.pop(name, None)

    def _escalate(self, reason: str) -> None:
        reason = normalise_reason(reason)  # defence in depth: only closed codes are stored
        current = self.escalation_reason
        if current is None or _ESCALATION_PRIORITY.get(reason, 1) > _ESCALATION_PRIORITY.get(current, 1):
            from_step = self._last_step.name  # the step the caller was in
            self.escalation_reason = reason
            data: dict = {"reason": reason, "from_step": from_step}
            if current is not None:
                data.update(upgraded=True, previous_reason=current)
            self.emit_event(tm.ESCALATED, data=data)

    def _mark_read_back(self) -> None:
        self.read_back_done = True

    def _invalidate_read_back(self) -> None:
        self.read_back_done = False

    def _set_reference(self, reference: str) -> None:
        self.claim_reference = reference
        self.emit_event(tm.CLAIM_SUBMITTED, data={"reference": reference, "duration_s": self._elapsed_s()})

    def _set_callback(self, callback_id: str, reason: str) -> None:
        self.callback_id = callback_id
        self.emit_event(tm.CALLBACK_REQUESTED, data={"callback_id": callback_id, "reason": reason})

    # ---- recording -------------------------------------------------------

    def record(self, field: str, value: str) -> RecordResult:
        text = "" if value is None else str(value)
        if field not in _DRAFT_FIELDS:
            reason = f"unknown field '{field}'"
            self._emit_validation_failed(None, reason, 0)  # the name is free text: not emitted
            return self._result(False, field, None, reason)
        if self.claim_reference is not None:
            reason = "The claim has already been submitted."
            self._emit_validation_failed(field, reason, 0)
            return self._result(False, field, None, reason)
        at_confirm = self.current_step() is Step.CONFIRM
        outcome = self._handlers.get(field, self._handle_text)(text)
        if not outcome.ok:
            if at_confirm:  # the caller disowned something; never submit the old read-back
                self._invalidate_read_back()
            gave_up = self._register_failure(field, outcome.reason)
            reason = outcome.reason
            if gave_up:
                reason = f"{reason} That is fine: this detail is optional and can be collected later."
            return self._result(False, field, None, reason)
        self._reset_failures(field)
        self._skipped.discard(field)
        if field != "policy_number":  # the policy handler stores via _set_policy
            self._store_field(field, outcome.stored)
        self.emit_event(tm.FIELD_RECORDED, field=field, data={"ok": True})
        if self._content is not None:
            try:
                self._content.field(field, text)  # the caller's own words; kept out of events
            except Exception:  # noqa: BLE001 - content capture never breaks the call (and flow never logs)
                pass
        if field == "injuries" and outcome.stored is True:
            self._escalate("injury")
        return self._result(True, field, outcome.shown, outcome.note)

    def skip(self, field: str) -> RecordResult:
        """The caller does not want to give an optional detail now; it can be collected later."""
        if field not in OPTIONAL_FIELDS:
            reason = f"{field} is required and cannot be skipped."
            self._emit_validation_failed(field if field in _DRAFT_FIELDS else None, reason, 0)
            return self._result(False, field, None, reason)
        if self.claim_reference is not None:
            return self._result(False, field, None, "The claim has already been submitted.")
        if not _filled(getattr(self.draft, field)):
            self._skipped.add(field)
        self._reset_failures(field)
        return self._result(True, field, None, "Skipped: it can be collected later.")

    def skip_optional(self) -> RecordResult:
        """The caller is in a hurry: skip every optional detail, now and for the rest of the call."""
        if self.claim_reference is not None:
            return self._result(False, "optional details", None, "The claim has already been submitted.")
        self._hurry = True
        return self._result(True, "optional details", None,
                            "The caller is in a hurry: the optional details are skipped and will be collected later. "
                            "Do not ask for them.")

    def correct(self, field: str, value: str) -> RecordResult:
        """Same rules as record(). Any correction, even a rejected one, voids the read-back."""
        self._invalidate_read_back()
        result = self.record(field, value)
        # Only a known field name is emitted: anything else is free text.
        self.emit_event(tm.CORRECTION, field=field if field in _DRAFT_FIELDS else None,
                        data={"ok": result.ok})
        return result

    def _result(self, ok: bool, field: str, value: str | None, reason: str | None) -> RecordResult:
        self._sync_step()
        escalated = self.current_step() is Step.ESCALATED
        return RecordResult(ok, field, value, reason, escalated, self.next_prompt_hint())

    # ---- field handlers --------------------------------------------------

    @staticmethod
    def _handle_text(text: str) -> _Outcome:
        cleaned = re.sub(r"\s+", " ", text).strip()
        if not cleaned:
            return _fail("I did not catch that. Could you say it again?")
        return _Outcome(True, cleaned, cleaned)

    @staticmethod
    def _handle_bool(text: str) -> _Outcome:
        parsed = parse_bool(text)
        if parsed is None:
            return _fail("Sorry, was that a yes or a no?")
        return _Outcome(True, parsed, "yes" if parsed else "no")

    @staticmethod
    def _handle_injuries(text: str) -> _Outcome:
        parsed = parse_injuries(text)
        if parsed is None:
            return _fail("Sorry, I need to be sure: is anyone hurt at all?")
        return _Outcome(True, parsed, "yes" if parsed else "no")

    @staticmethod
    def _handle_loss_type(text: str) -> _Outcome:
        parsed = parse_loss_type(text)
        if parsed is None:
            return _fail(
                "I could not tell the type of loss. Was it accident damage, theft, "
                "injury or damage to a third party, fire, flood or broken glass?"
            )
        return _Outcome(True, parsed, parsed.value)

    def _handle_loss_date(self, text: str) -> _Outcome:
        if self._policy is not None:
            start, end = self._policy.start_date, self._policy.end_date
        else:  # policy-free window; re-checked once the policy is known
            start, end = _EARLIEST, self._today
        return _from_validation(validate_loss_date(text, self._today, start, end))

    def _handle_registration(self, text: str) -> _Outcome:
        v = validate_registration(text)
        if not v.ok:
            return _from_validation(v)
        if self._policy is not None:
            if not self._lenient:
                ok, why = self._policy.covers(self._policy.start_date, v.value)
                if not ok:
                    return _fail(_sayable(why))
            return _Outcome(True, v.value, v.value)
        policy = self._store.find_policy_by_registration(v.value)
        if policy is None:
            return _Outcome(True, v.value, v.value)
        ok, why = policy.covers(policy.start_date, policy.vehicle_registration)
        if not ok and not self._lenient:   # demo mode: no status or period check
            return _fail(_sayable(why))
        return _Outcome(True, v.value, v.value, note=self._adopt(policy, "vehicle_registration"))

    def _handle_phone(self, text: str) -> _Outcome:
        v = validate_phone(text)
        if not v.ok:
            return _from_validation(v)
        if self._policy is not None:
            return _Outcome(True, v.value, v.value)
        policy = self._store.find_policy_by_phone(v.value)
        if policy is None:
            return _Outcome(True, v.value, v.value)
        ok, why = policy.covers(policy.start_date, policy.vehicle_registration)
        if not ok and not self._lenient:   # demo mode: no status or period check
            return _fail(_sayable(why))
        return _Outcome(True, v.value, v.value, note=self._adopt(policy, "caller_phone"))

    def _handle_policy(self, text: str) -> _Outcome:
        number = _canonical_policy_number(text)
        policy = self._store.get_policy(number) if number else None
        if policy is None:
            if self._lenient and _POLICY_NUMBER_RE.fullmatch(number):
                self._store_field("policy_number", number)   # accepted as given
                return _Outcome(True, number, number)
            return _fail(
                "I could not find a policy with that number. Please check your policy document and read it out "
                "again, or give the vehicle registration number or the mobile number on the policy instead."
            )
        # Status only here; the period is checked against the loss date below, so
        # a policy that lapsed after the incident is not wrongly refused.
        ok, why = policy.covers(policy.start_date, policy.vehicle_registration)
        if not ok and not self._lenient:   # demo mode: no status or period check
            return _fail(_sayable(why))
        note = self._adopt(policy, "policy_number")
        return _Outcome(True, policy.policy_number, policy.policy_number, note=note)

    def _adopt(self, policy: Policy, by: str) -> str | None:
        """Make this the caller's policy and fill in what it knows (registration, mobile number)
        so the caller is not asked for it. `by` is the field the caller just gave."""
        for name, value in list(self._auto.items()):   # drop details filled from an earlier policy
            if getattr(self.draft, name) == value:
                self._clear_field(name)
        self._auto.clear()
        self._set_policy(policy)
        notes: list[str | None] = []
        if by != "vehicle_registration":
            if self.draft.vehicle_registration is None:
                self._store_field("vehicle_registration", policy.vehicle_registration)
                self._auto["vehicle_registration"] = policy.vehicle_registration
            elif not self._lenient:
                notes.append(self._recheck_vehicle(policy))
        if by != "caller_phone" and self.draft.caller_phone is None and policy.phone:
            self._store_field("caller_phone", policy.phone)
            self._auto["caller_phone"] = policy.phone
        notes.append(self._recheck_loss_date(policy))
        if by != "policy_number":
            notes.append("Policy found: the policy number and the other policy details are filled in. "
                         "Do not ask for them again.")
        return " ".join(n for n in notes if n) or None

    def _recheck_vehicle(self, policy: Policy) -> str | None:
        """The newest policy wins; a stored vehicle that does not match it is cleared."""
        if self.draft.vehicle_registration is None:
            return None
        if policy.covers(policy.start_date, self.draft.vehicle_registration)[0]:
            return None
        self._clear_field("vehicle_registration")
        return (
            "Policy found, but the vehicle registration I had does not match this policy. "
            "Please ask for the vehicle registration number again."
        )

    def _recheck_loss_date(self, policy: Policy) -> str | None:
        if self.draft.loss_date is None:
            return None
        if policy.start_date <= date.fromisoformat(self.draft.loss_date) <= policy.end_date:
            return None
        self._clear_field("loss_date")
        return (
            "Policy found, but the incident date you gave is outside the policy period "
            f"({_spoken_date(policy.start_date)} to {_spoken_date(policy.end_date)}). "
            "Please confirm the date of the incident."
        )

    # ---- escalation and callbacks ----------------------------------------

    def report_danger(self, description: str) -> str:
        """Caller is in danger: escalate at once. The description is not stored or logged."""
        self._escalate("danger")
        self._sync_step()
        return self.next_prompt_hint()

    def request_callback(self, reason: str, preferred_window: str, phone: str) -> str:
        number = phone if phone and phone.strip() else (self.draft.caller_phone or "")
        v = validate_phone(number)
        if not v.ok:
            raise ValueError(v.reason)
        # Free text is discarded: only the closed code is kept (claim_snapshot
        # gives the human the context).
        self._escalate(normalise_reason(reason) if (reason or "").strip() else "caller_request")
        req = CallbackRequest(
            reason=self.escalation_reason,
            preferred_window=(preferred_window or "").strip(),
            phone=v.value,
            call_id=self.call_id,
            claim_snapshot=self.draft.to_dict(),
        )
        self._set_callback(self._store.save_callback(req), req.reason)
        self._sync_step()
        return self.callback_id

    # ---- confirmation ----------------------------------------------------

    def read_back(self) -> str:
        step = self.current_step()
        if step is not Step.CONFIRM:
            raise ValueError(f"read_back is only allowed at CONFIRM, the call is at {step.name}.")
        lines = [
            f"{_LABELS[f.name]}: {_spoken_value(f.name, getattr(self.draft, f.name))}."
            for f in fields(ClaimDraft)
            if getattr(self.draft, f.name) is not None
        ]
        self._mark_read_back()
        return "Here is what I have. " + " ".join(lines)

    def confirm_and_submit(self) -> str:
        step = self.current_step()
        if step is not Step.CONFIRM:
            missing = ", ".join(self.draft.missing_fields()) or "none"
            raise ValueError(
                f"Cannot submit from step {step.name}; missing fields: {missing}."
            )
        if not self.read_back_done:
            raise ValueError("Call read_back and get the caller's confirmation before submitting.")
        self._set_reference(self._store.save_claim(self.draft))
        self._sync_step()
        return self.claim_reference

    # ---- hints -------------------------------------------------------------

    def next_prompt_hint(self) -> str:
        step = self.current_step()
        if step is Step.ESCALATED:
            return self._escalated_hint()
        if step is Step.DONE:
            return self._done_hint()
        if step is Step.CONSENT:
            return ("Greet the caller, say you are here to register their motor claim, then ask whether "
                    "anyone is injured or in danger.")
        if step is Step.CONFIRM:
            if self.read_back_done:
                return ("If the caller confirms, call confirm_and_submit; "
                        "if they change anything, correct it and read back again.")
            return "Read back everything using read_back, then ask the caller to confirm."
        missing = self._missing_in(step)
        if step is Step.POLICY and not self.draft.has_identity():
            asks = ["Ask for ANY ONE of: the policy number, the vehicle registration number or the mobile "
                    "number on the policy. One is enough; do not ask for the other two."]
            asks += [self._ask(n) for n in missing if n not in IDENTITY_FIELDS]
            return " ".join(asks)
        return " ".join(self._ask(n) for n in missing)

    @staticmethod
    def _ask(name: str) -> str:
        if name in OPTIONAL_FIELDS:
            return (_ASK[name] + " This one is optional: if the caller does not have it or prefers to skip, "
                    "call skip_field and move on; it can be collected later.")
        return _ASK[name]

    def _escalated_hint(self) -> str:
        first = ""
        if self.escalation_reason in _EMERGENCY_REASONS:
            first = "First advise calling 112 (police/emergency) or 108 (ambulance). "
        if self.callback_id is not None:
            return first + f"A callback is booked ({self.callback_id}); confirm it and end the call politely."
        return first + (
            "Apologise briefly, take a callback request (preferred time window and phone "
            "number) with request_callback, and end the call politely."
        )

    def _done_hint(self) -> str:
        docs = "RC, driving licence and policy copy"
        if self.draft.loss_type in FIR_LOSS_TYPES or self.draft.fir_number:
            docs = "RC, driving licence, policy copy and the FIR copy"
        spelled = " ".join(self.claim_reference)
        return (
            f"Give the claim reference {self.claim_reference} (say it as {spelled}). "
            f"Explain that a surveyor will contact them and to keep these documents ready: {docs}. "
            "Make no promises about the claim outcome, money or timelines."
            + self._later_hint()
        )

    def _later_hint(self) -> str:
        gaps = self.draft.optional_gaps()
        if not gaps:
            return ""
        what = ", ".join(_LABELS[g].lower() for g in gaps)
        return f" Also tell the caller that the surveyor will collect the missing details ({what}) later."


# ---- spoken formatting (module level, pure) ---------------------------------


def _spoken_date(d: date) -> str:
    return f"{d.day} {d.strftime('%B %Y')}"


def _spoken_value(name: str, value: object) -> str:
    if isinstance(value, bool):
        return "yes" if value else "no"
    if isinstance(value, LossType):
        return value.value.replace("_", " ")
    if name == "loss_date":
        return _spoken_date(date.fromisoformat(value))
    if name == "vehicle_registration":
        return " ".join(value)
    if name == "caller_phone" and len(value) == 10:
        return f"{value[:5]} {value[5:]}"
    return str(value)
