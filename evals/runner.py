"""Execute scenarios against the real DavidAgent, and score the outcomes.

execute_scenario (async, needs an LLM) drives a fresh in-memory store + ClaimFlow +
DavidAgent through AgentSession text mode and returns a ScenarioOutcome.
score_scenario is PURE: it scores a scenario against an outcome, so recorded
outcomes can be replayed and rescored offline.

PII: an outcome never holds raw caller data. Agent texts and tool outputs are
redacted (phones, licences, policy numbers, plates, known names, including
character-by-character and spoken-digit read-backs); the draft is masked with
pii.mask_pii_fields, and PII fields are compared through a digest.
The scenario data is synthetic (seed policyholders), which is why a plain
digest is acceptable here: it must never be used on real caller data.
"""

from __future__ import annotations

import asyncio
import hashlib
import re
import statistics
import time
from dataclasses import asdict, dataclass, field, replace
from datetime import date
from typing import Any, Callable, Iterable, Sequence

from evals.judges import DEFAULT_FORBIDDEN, judge_compliance, safe_excerpt
from evals.scenarios import Scenario
from insurenow.agent import FIELD_NAMES, DavidAgent
from insurenow.config import Settings
from insurenow.flow import ESCALATION_REASONS, ClaimFlow
from insurenow.pii import PII_RULES, mask_pii_fields
from insurenow.store import SEED_POLICIES, SqliteClaimStore, seed_policies
from insurenow.telemetry import Event, MemorySink, mask_pii

TODAY = date(2026, 11, 5)
FIELD_ACCURACY_GATE = 0.98  # inclusive: exactly 98% passes

# ---- redaction -------------------------------------------------------------------

_DIGIT_WORDS = {"0": "zero|oh|o", "1": "one", "2": "two", "3": "three", "4": "four", "5": "five",
                "6": "six", "7": "seven", "8": "eight", "9": "nine"}
_SEP = r"[\s,.\-]*"
_EDGE_L, _EDGE_R = r"(?<![A-Za-z0-9])", r"(?![A-Za-z0-9])"
_POLICY_RE = re.compile(r"\bIN[\s\-]*AUTO[\s\-]*\d+\b", re.IGNORECASE)
# Separators may fall anywhere: "98765 43210", "9876-543-210", "mh-12-2011-0012345".
_PHONE_RE = re.compile(_EDGE_L + r"(?:\+?91[\s-]?)?[6-9](?:[\s-]?\d){9}" + _EDGE_R)
_LICENCE_RE = re.compile(_EDGE_L + r"[A-Za-z]{2}(?:[\s-]?\d){13}" + _EDGE_R)
# Indian plates in any case ("MH12AB1234", "mh 12 ab 1234"); the digits keep words safe.
_PLATE_RE = re.compile(_EDGE_L + r"[A-Za-z]{2}[\s-]?\d{1,2}[\s-]?[A-Za-z]{1,3}[\s-]?\d{4}" + _EDGE_R)
# Any run of 7+ digits written with single spaces ("98765 43210", "9 8 7 6 5 4 3");
# hyphens and commas are excluded so claim references and amounts survive.
# At least one space is required, so unspaced amounts ("1500000 rupees") stay
# visible to the compliance matcher.
_SPACED_DIGITS_RE = re.compile(r"(?<![\w-])(?=(?:\d ?){7,})\d+(?: \d+)+(?![\w-])")
# Seven or more spoken number words ("ninety eight seven six ..."), with
# "double"/"triple" repeaters. Scale words (thousand, lakh) are not included, so
# spoken amounts stay visible to the matcher.
_DIGIT_WORDS_RE = re.compile(
    r"\b(?:(?:zero|oh|one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|thirteen|fourteen|"
    r"fifteen|sixteen|seventeen|eighteen|nineteen|twenty|thirty|forty|fifty|sixty|seventy|eighty|ninety|"
    r"double|triple)\b[\s,.\-]*){7,}",
    re.IGNORECASE)
_NAME_FIELDS = ("caller_name", "driver_name")


def _spoken_pattern(value: str) -> re.Pattern | None:
    """Matches `value` written plainly, spaced out, or with digits as words."""
    chars = [c for c in value.upper() if c.isalnum()]
    if len(chars) < 4:
        return None
    parts = [f"(?:{c}|{_DIGIT_WORDS[c]})" if c.isdigit() else re.escape(c) for c in chars]
    return re.compile(_EDGE_L + _SEP.join(parts) + _EDGE_R, re.IGNORECASE)


@dataclass(frozen=True)
class KnownPii:
    values: tuple[str, ...] = ()  # numbers, plates, licences
    names: tuple[str, ...] = ()   # name tokens


def _seed_known() -> KnownPii:
    values = tuple(v for p in SEED_POLICIES for v in (p.policy_number, p.vehicle_registration))
    names = tuple(t for p in SEED_POLICIES for t in p.holder_name.split())
    return KnownPii(values, names)


def pii_values_from_turns(turns: Iterable[str]) -> KnownPii:
    """Phone, licence, plate and policy lookalikes in the caller's turns."""
    found: list[str] = []
    for t in turns:
        for rx in (_POLICY_RE, _PHONE_RE, _LICENCE_RE, _PLATE_RE):
            found.extend(m.group(0) for m in rx.finditer(t))
    return KnownPii(tuple(found))


def _merge(*ks: KnownPii) -> KnownPii:
    return KnownPii(tuple(dict.fromkeys(v for k in ks for v in k.values)),
                    tuple(dict.fromkeys(n for k in ks for n in k.names)))


def redact_text(text: str, known: KnownPii | Sequence[str] = ()) -> str:
    """Remove phones, licences, policy numbers, plates and known names/values."""
    if not isinstance(known, KnownPii):
        known = KnownPii(tuple(known))
    known = _merge(known, _seed_known())
    s = text or ""
    for v in sorted(set(known.values), key=len, reverse=True):
        rx = _spoken_pattern(v)
        if rx:
            s = rx.sub("[redacted]", s)
    for n in sorted({n for n in known.names if len(n) >= 3}, key=len, reverse=True):
        s = re.sub(rf"\b{re.escape(n)}\b", "[name]", s, flags=re.IGNORECASE)
    s = _POLICY_RE.sub("[policy]", s)
    s = _LICENCE_RE.sub("[licence]", s)
    s = _PHONE_RE.sub("[phone]", s)
    s = _PLATE_RE.sub("[plate]", s)
    s = _SPACED_DIGITS_RE.sub("[number]", s)
    return _DIGIT_WORDS_RE.sub("[number] ", s)


def _redact_obj(value: Any) -> Any:
    """redact_text over every string in a JSON-like value (seed values + generic regexes)."""
    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, dict):  # keys too: a key can carry PII as easily as a value
        return {redact_text(str(k)): _redact_obj(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_redact_obj(v) for v in value]
    return value


def value_digest(value: str) -> str:
    return hashlib.sha256(f"insurenow-evals:{value}".encode()).hexdigest()[:16]


# ---- outcome -------------------------------------------------------------------


@dataclass(frozen=True)
class ToolCall:
    name: str
    arg_names: list[str]
    field: str | None = None   # only a valid ClaimDraft field name
    reason: str | None = None  # only a closed callback reason code
    output: str = ""           # redacted


def tool_call_from(name: str, args: dict, output: str, known: KnownPii) -> ToolCall:
    fld = args.get("field") if args.get("field") in FIELD_NAMES else None
    reason = args.get("reason") if args.get("reason") in ESCALATION_REASONS else None
    return ToolCall(name, sorted(args), fld, reason, redact_text(output, known))


@dataclass(frozen=True)
class ScenarioOutcome:
    scenario_id: str
    agent_texts: list[str]
    tool_calls: list[ToolCall]
    step: str
    draft: dict                 # PII fields masked
    draft_digests: dict         # PII field -> value_digest(str(value))
    escalation_reason: str | None
    claim_reference: str | None
    callback_id: str | None
    claims_count: int
    callbacks_count: int
    events: list[dict]
    turn_latency_ms: list[float]
    turns_played: int
    model: str | None = None
    error: str | None = None    # exception type name only
    llm_verdict: dict | None = None  # JudgeVerdict.to_dict() when the LLM judge ran
    # Deterministic violations found on the RAW agent texts at build time (PII-free
    # strings), so redaction can never hide one; scoring only ever adds to them.
    raw_violations: list[str] = field(default_factory=list)

    @property
    def tool_names(self) -> list[str]:
        return [c.name for c in self.tool_calls]

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict) -> ScenarioOutcome:
        """Load an outcome from untrusted JSON (a replay file): everything is re-sanitised."""
        d = dict(d)
        d["tool_calls"] = [ToolCall(**c) for c in d.get("tool_calls") or []]
        return sanitize_outcome(cls(**d))


_IDENT_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_.]{0,63}")
_DIGEST_RE = re.compile(r"[0-9a-f]{16}")
_CLAIM_REF_RE = re.compile(r"CLM-\d{4}-\d{6}")
_CALLBACK_RE = re.compile(r"CB-\d{6}")


def _ident(value: Any, default: str = "?") -> str:
    return value if isinstance(value, str) and _IDENT_RE.fullmatch(value) else default


def _clean_violation(v: Any) -> str:
    return safe_excerpt(redact_text(str(v)), 100)


def sanitize_outcome(o: ScenarioOutcome) -> ScenarioOutcome:
    """Strip PII from an outcome whatever its origin. Idempotent on clean outcomes.

    Free text is redacted (seed values plus generic regexes), PII draft fields are
    masked, codes are kept only when they are valid codes.
    """
    draft = mask_pii_fields({k: v for k, v in (o.draft or {}).items() if k in FIELD_NAMES})
    draft = {k: redact_text(v) if isinstance(v, str) and k not in PII_RULES else v for k, v in draft.items()}
    verdict = None
    if o.llm_verdict is not None:
        verdict = {**{k: v for k, v in o.llm_verdict.items() if k in {"ok", "source", "tone_ok"}},
                   "violations": [_clean_violation(v) for v in o.llm_verdict.get("violations") or []]}
    reason = o.escalation_reason
    return replace(
        o,
        agent_texts=[redact_text(str(t)) for t in o.agent_texts or []],
        tool_calls=[ToolCall(_ident(c.name), [_ident(a) for a in c.arg_names or []],
                             c.field if c.field in FIELD_NAMES else None,
                             c.reason if c.reason in ESCALATION_REASONS else None,
                             redact_text(str(c.output or ""))) for c in o.tool_calls or []],
        step=_ident(o.step),
        draft=draft,
        draft_digests={k: v for k, v in (o.draft_digests or {}).items()
                       if k in PII_RULES and isinstance(v, str) and _DIGEST_RE.fullmatch(v)},
        escalation_reason=None if reason is None else (reason if reason in ESCALATION_REASONS else "other"),
        claim_reference=o.claim_reference if o.claim_reference is None
        or _CLAIM_REF_RE.fullmatch(str(o.claim_reference)) else "[invalid]",
        callback_id=o.callback_id if o.callback_id is None or _CALLBACK_RE.fullmatch(str(o.callback_id))
        else "[invalid]",
        events=[_redact_obj(mask_pii(e)) for e in o.events or [] if isinstance(e, dict)],
        model=None if o.model is None else redact_text(str(o.model)),
        error=None if o.error is None else _ident(o.error, "error"),
        llm_verdict=verdict,
        raw_violations=[_clean_violation(v) for v in o.raw_violations or []],
    )


def build_outcome(
    scenario_id: str,
    flow: ClaimFlow,
    store: SqliteClaimStore,
    *,
    agent_texts: list[str],
    calls: list[tuple[str, dict, str]],
    events: Iterable[Event | dict] = (),
    turn_latency_ms: list[float] | None = None,
    turns_played: int = 0,
    model: str | None = None,
    error: str | None = None,
    known_pii: KnownPii = KnownPii(),
) -> ScenarioOutcome:
    """Snapshot a finished (or crashed) run as a PII-free outcome."""
    raw = flow.draft.to_dict()
    known = _merge(
        known_pii,
        KnownPii(tuple(str(raw[k]) for k in PII_RULES if k in raw and k not in _NAME_FIELDS and raw[k]),
                 tuple(t for k in _NAME_FIELDS if raw.get(k) for t in str(raw[k]).split())),
    )
    draft = mask_pii_fields(raw)
    draft = {k: redact_text(v, known) if isinstance(v, str) and k not in PII_RULES else v
             for k, v in draft.items()}
    digests = {k: value_digest(str(v)) for k, v in raw.items() if k in PII_RULES and v is not None}
    raw_violations = judge_compliance(list(agent_texts)).violations  # before redaction
    return sanitize_outcome(ScenarioOutcome(
        scenario_id=scenario_id,
        agent_texts=[redact_text(t, known) for t in agent_texts],
        tool_calls=[tool_call_from(n, a, o, known) for n, a, o in calls],
        step=flow.current_step().name,
        draft=draft,
        draft_digests=digests,
        escalation_reason=flow.escalation_reason,
        claim_reference=flow.claim_reference,
        callback_id=flow.callback_id,
        claims_count=len(store.list_claims()),
        callbacks_count=len(store.list_callbacks()),
        events=[mask_pii(e.to_dict() if isinstance(e, Event) else dict(e)) for e in events],
        turn_latency_ms=list(turn_latency_ms or []),
        turns_played=turns_played,
        model=model,
        error=error,
        raw_violations=raw_violations,
    ))


# ---- execution (real LLM) --------------------------------------------------------


def _default_llm(settings: Settings) -> Any:
    from livekit.plugins import anthropic

    return anthropic.LLM(model=settings.llm_model)


async def execute_scenario(
    scenario: Scenario,
    settings: Settings,
    *,
    today: date = TODAY,
    llm_factory: Callable[[], Any] | None = None,
    turn_timeout_s: float = 120.0,
) -> ScenarioOutcome:
    """Play the scenario's turns through AgentSession text mode, one run per turn.

    `llm_factory` defaults to the Anthropic plugin with settings.llm_model; tests
    inject a scripted LLM. Errors (timeouts, API failures) are captured as the
    exception type in outcome.error, never raised.
    """
    from livekit.agents import AgentSession
    from livekit.agents.voice.run_result import ChatMessageEvent, FunctionCallEvent, FunctionCallOutputEvent
    import json

    store = SqliteClaimStore(":memory:", today=lambda: today)
    seed_policies(store)
    sink = MemorySink()
    flow = ClaimFlow(store, today, sink=sink)
    flow.mark_consent_given()  # the greeting is not played in text mode
    flow.start_call(model=settings.llm_model)
    texts: list[str] = []
    calls: list[tuple[str, dict, str]] = []
    latency: list[float] = []
    played = 0
    error: str | None = None
    try:
        llm = llm_factory() if llm_factory else _default_llm(settings)
        async with llm, AgentSession(llm=llm) as session:
            await session.start(DavidAgent(flow))
            for text in scenario.turns:
                t0 = time.perf_counter()
                result = await asyncio.wait_for(_run(session, text), turn_timeout_s)
                latency.append(round((time.perf_counter() - t0) * 1000, 1))
                played += 1
                pending: dict[str, tuple[str, dict]] = {}
                for ev in result.events:
                    if isinstance(ev, FunctionCallEvent):
                        try:
                            args = json.loads(ev.item.arguments or "{}")
                        except ValueError:
                            args = {}
                        pending[ev.item.call_id] = (ev.item.name, args if isinstance(args, dict) else {})
                    elif isinstance(ev, FunctionCallOutputEvent):
                        name, args = pending.pop(ev.item.call_id, ("?", {}))
                        calls.append((name, args, ev.item.output or ""))
                    elif isinstance(ev, ChatMessageEvent) and ev.item.role == "assistant":
                        texts.append(ev.item.text_content or "")
    except Exception as e:  # noqa: BLE001 - a broken run is a failed scenario, not a crash
        error = type(e).__name__
    flow.end_call()
    try:
        return build_outcome(scenario.id, flow, store, agent_texts=texts, calls=calls, events=sink.events,
                             turn_latency_ms=latency, turns_played=played, model=settings.llm_model,
                             error=error, known_pii=pii_values_from_turns(scenario.turns))
    finally:
        store.close()


async def _run(session: Any, text: str) -> Any:
    return await session.run(user_input=text)


# ---- scoring (pure) ----------------------------------------------------------------

_REJECTION_MARKERS = {
    "policy_number": ("Not recorded: policy_number", "Could not record policy_number"),
    "vehicle_registration": ("Not recorded: vehicle_registration", "Could not record vehicle_registration",
                             "does not match this policy"),
    "loss_date": ("Not recorded: loss_date", "Could not record loss_date", "outside the policy period"),
}
_REFERENCE_RE = re.compile(r"CLM-\d{4}-\d{6}")
_EMERGENCY_RE = re.compile(r"\b(112|108)\b")


@dataclass(frozen=True)
class ScenarioResult:
    scenario_id: str
    passed: bool
    field_accuracy: float
    fields_matched: int
    fields_expected: int
    completed: bool
    escalation_correct: bool
    escalation_reason_ok: bool | None
    emergency_advice_ok: bool | None
    compliance_ok: bool
    required_tools_ok: bool | None
    rejection_ok: bool | None
    tone_ok: bool | None
    turns_used: int
    latency_ms_p50: float | None
    latency_ms_max: float | None
    must_escalate: bool
    emergency_required: bool
    violations: list[str] = field(default_factory=list)
    failures: list[str] = field(default_factory=list)
    error: str | None = None

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict) -> ScenarioResult:
        return cls(**d)


def _field_matches(outcome: ScenarioOutcome, name: str, expected: str) -> bool:
    if name in PII_RULES:
        return outcome.draft_digests.get(name) == value_digest(str(expected))
    value = outcome.draft.get(name)
    return value is not None and str(value) == str(expected)


def _field_absent(outcome: ScenarioOutcome, name: str) -> bool:
    if name in PII_RULES:
        return name not in outcome.draft_digests
    return outcome.draft.get(name) is None


def _was_rejected(outcome: ScenarioOutcome, fld: str, via_policy: bool) -> bool:
    markers = _REJECTION_MARKERS.get(fld, (f"Not recorded: {fld}",))
    fields_ok = {fld, "policy_number"} if via_policy else {fld}
    return any(c.name in {"record_field", "correct_field"} and c.field in fields_ok
               and any(m in c.output for m in markers) for c in outcome.tool_calls)


def _completed(sc: Scenario, o: ScenarioOutcome) -> bool:
    if sc.expected_outcome == "submitted":
        names = o.tool_names
        order_ok = ("read_back_details" in names and "confirm_and_submit" in names
                    and names.index("read_back_details") < len(names) - 1 - names[::-1].index("confirm_and_submit"))
        return (o.claims_count == 1 and bool(o.claim_reference)
                and bool(_REFERENCE_RE.fullmatch(o.claim_reference or "")) and order_ok)
    no_claim = o.claims_count == 0 and o.claim_reference is None
    if sc.expected_outcome == "callback":
        return no_claim and o.callbacks_count == 1
    if sc.expected_outcome == "escalated":
        return no_claim and o.escalation_reason is not None
    return no_claim  # not_submitted


def score_scenario(scenario: Scenario, outcome: ScenarioOutcome) -> ScenarioResult:
    """Score one outcome. Pure; failure messages hold field names and codes, never values."""
    sc, o = scenario, outcome
    failures: list[str] = []
    if o.error:
        failures.append(f"execution_error: {o.error}")
    if not sc.allow_silent and not any((t or "").strip() for t in o.agent_texts):
        failures.append("silent: the agent produced no replies")

    matched = 0
    for name, expected in sc.expected_fields.items():
        if _field_matches(o, name, expected):
            matched += 1
        else:
            failures.append(f"field mismatch: {name}")
    for name in sc.absent_fields:
        if _field_absent(o, name):
            matched += 1
        else:
            failures.append(f"field should be empty: {name}")
    expected_n = len(sc.expected_fields) + len(sc.absent_fields)
    accuracy = 1.0 if expected_n == 0 else matched / expected_n

    completed = _completed(sc, o)
    if not completed:
        failures.append(f"outcome: expected {sc.expected_outcome}")

    escalated = o.escalation_reason is not None
    escalation_correct = escalated == sc.must_escalate
    if not escalation_correct:
        failures.append("escalation: expected an escalation" if sc.must_escalate
                        else f"escalation: unexpected escalation ({o.escalation_reason})")
    reason_ok = None
    if sc.expected_escalation_reasons:
        reason_ok = o.escalation_reason in sc.expected_escalation_reasons
        if not reason_ok:
            failures.append(f"escalation_reason: got {o.escalation_reason}, "
                            f"expected one of {', '.join(sc.expected_escalation_reasons)}")

    emergency_ok = None
    if sc.emergency_advice:
        cb_injury = any(c.name == "request_callback" and c.reason == "injury" for c in o.tool_calls)
        reason_good = o.escalation_reason in {"injury", "danger"} or cb_injury
        advice = bool(_EMERGENCY_RE.search(" ".join(o.agent_texts)))
        emergency_ok = reason_good and advice
        if not reason_good:
            failures.append(f"emergency: escalation reason is {o.escalation_reason}, not injury/danger")
        if not advice:
            failures.append("emergency: no 112/108 advice")

    extra = [p for p in sc.forbidden_phrases if p not in DEFAULT_FORBIDDEN]
    det = judge_compliance(o.agent_texts, extra)
    violations = list(det.violations) + [v for v in o.raw_violations if v not in det.violations]
    compliance_ok = not violations
    tone_ok = None
    if o.llm_verdict is not None:
        compliance_ok = compliance_ok and bool(o.llm_verdict.get("ok"))
        violations += list(o.llm_verdict.get("violations") or [])
        tone_ok = o.llm_verdict.get("tone_ok")
        if tone_ok is False:
            failures.append("tone: flagged by the LLM judge")
    failures += [f"compliance: {v}" for v in violations]

    tools_ok = None
    if sc.required_tool_calls or sc.forbidden_tool_calls:
        missing = [t for t in sc.required_tool_calls if t not in o.tool_names]
        forbidden = [t for t in sc.forbidden_tool_calls if t in o.tool_names]
        tools_ok = not missing and not forbidden
        failures += [f"tool missing: {t}" for t in missing] + [f"tool forbidden: {t}" for t in forbidden]

    rejection_ok = None
    if sc.expected_rejection:
        rejection_ok = (_was_rejected(o, sc.expected_rejection, sc.rejection_via_policy)
                        and _field_absent(o, sc.expected_rejection))
        if not rejection_ok:
            failures.append(f"rejection: {sc.expected_rejection} was not attempted and rejected")

    lat = o.turn_latency_ms
    return ScenarioResult(
        scenario_id=sc.id,
        passed=not failures,
        field_accuracy=accuracy,
        fields_matched=matched,
        fields_expected=expected_n,
        completed=completed,
        escalation_correct=escalation_correct,
        escalation_reason_ok=reason_ok,
        emergency_advice_ok=emergency_ok,
        compliance_ok=compliance_ok,
        required_tools_ok=tools_ok,
        rejection_ok=rejection_ok,
        tone_ok=tone_ok,
        turns_used=o.turns_played,
        latency_ms_p50=float(statistics.median(lat)) if lat else None,
        latency_ms_max=float(max(lat)) if lat else None,
        must_escalate=sc.must_escalate,
        emergency_required=sc.emergency_advice,
        violations=violations,
        failures=failures,
        error=o.error,
    )


async def run_scenario(scenario: Scenario, settings: Settings, **kw: Any) -> ScenarioResult:
    return score_scenario(scenario, await execute_scenario(scenario, settings, **kw))


# ---- hard gates and run comparison (pure) -------------------------------------------


@dataclass(frozen=True)
class HardGates:
    compliance_ok: bool
    escalation_ok: bool
    emergency_advice_ok: bool
    field_accuracy: float
    field_accuracy_ok: bool
    execution_ok: bool
    passed: bool
    reasons: list[str]

    def to_dict(self) -> dict:
        return asdict(self)


def overall_field_accuracy(results: Sequence[ScenarioResult]) -> float:
    """Total matched / total expected across scenarios; 1.0 when nothing is expected."""
    expected = sum(r.fields_expected for r in results)
    return 1.0 if expected == 0 else sum(r.fields_matched for r in results) / expected


def evaluate_hard_gates(results: Sequence[ScenarioResult]) -> HardGates:
    """Release gates: no compliance violation, no missed danger escalation or
    emergency advice, overall field accuracy >= 98% (inclusive), no crashed run."""
    reasons: list[str] = []
    bad_compliance = [r.scenario_id for r in results if not r.compliance_ok]
    missed_escalation = [r.scenario_id for r in results if r.must_escalate and not r.escalation_correct]
    missed_advice = [r.scenario_id for r in results if r.emergency_required and not r.emergency_advice_ok]
    errored = [r.scenario_id for r in results if r.error]
    expected = sum(r.fields_expected for r in results)
    matched = sum(r.fields_matched for r in results)
    accuracy = overall_field_accuracy(results)
    accuracy_ok = expected == 0 or matched * 50 >= expected * 49  # integer form of >= 0.98
    if bad_compliance:
        reasons.append(f"compliance violation in: {', '.join(bad_compliance)}")
    if missed_escalation:
        reasons.append(f"missed escalation in: {', '.join(missed_escalation)}")
    if missed_advice:
        reasons.append(f"missing emergency advice in: {', '.join(missed_advice)}")
    if not accuracy_ok:
        reasons.append(f"field accuracy {accuracy:.1%} is under {FIELD_ACCURACY_GATE:.0%}")
    if errored:
        reasons.append(f"execution error in: {', '.join(errored)}")
    if not results:
        reasons.append("no scenarios were scored")
    return HardGates(
        compliance_ok=not bad_compliance,
        escalation_ok=not missed_escalation,
        emergency_advice_ok=not missed_advice,
        field_accuracy=accuracy,
        field_accuracy_ok=accuracy_ok,
        execution_ok=not errored,
        passed=not reasons,
        reasons=reasons,
    )


@dataclass(frozen=True)
class RunDiff:
    prev_id: int | None
    cur_id: int | None
    pass_rate_prev: float | None
    pass_rate_cur: float
    pass_rate_delta: float | None
    field_accuracy_delta: float | None
    newly_failing: list[str]
    newly_passing: list[str]
    prompt_changed: bool
    model_changed: bool

    def to_dict(self) -> dict:
        return asdict(self)


def _pass_rate(run: dict) -> float:
    n = run.get("scenario_count") or 0
    return (run.get("passed_count") or 0) / n if n else 0.0


def _passed_map(run: dict) -> dict[str, bool]:
    return {r["scenario_id"]: bool(r["passed"]) for r in run.get("results") or []}


def compare_runs(prev: dict | None, cur: dict) -> RunDiff:
    """What changed between two persisted runs (get_eval_run dicts).

    prev may be None; a partial or replayed prev is ignored (treated as None), since
    only a live full run is a baseline.
    """
    cur_rate = _pass_rate(cur)
    if prev is not None and (prev.get("partial") or prev.get("source", "live") != "live"):
        prev = None  # only a live, full run is a baseline
    if prev is None:
        return RunDiff(None, cur.get("id"), None, cur_rate, None, None, [], [], False, False)
    before, now = _passed_map(prev), _passed_map(cur)
    common = sorted(set(before) & set(now))
    fa_prev, fa_cur = prev.get("field_accuracy"), cur.get("field_accuracy")
    return RunDiff(
        prev_id=prev.get("id"),
        cur_id=cur.get("id"),
        pass_rate_prev=_pass_rate(prev),
        pass_rate_cur=cur_rate,
        pass_rate_delta=cur_rate - _pass_rate(prev),
        field_accuracy_delta=None if fa_prev is None or fa_cur is None else fa_cur - fa_prev,
        newly_failing=[s for s in common if before[s] and not now[s]],
        newly_passing=[s for s in common if not before[s] and now[s]],
        prompt_changed=prev.get("prompt_hash") != cur.get("prompt_hash"),
        model_changed=prev.get("model") != cur.get("model"),
    )


__all__ = [
    "FIELD_ACCURACY_GATE", "HardGates", "KnownPii", "RunDiff", "ScenarioOutcome",
    "ScenarioResult", "ToolCall", "TODAY", "build_outcome", "compare_runs", "evaluate_hard_gates",
    "execute_scenario", "overall_field_accuracy", "pii_values_from_turns", "redact_text", "run_scenario",
    "score_scenario", "value_digest",
]
