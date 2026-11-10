"""Scripted-caller conversations against the real LLM, in AgentSession text mode.

Every test needs ANTHROPIC_API_KEY and is skipped without it. They use the real
ArunAgent, an in-memory SqliteClaimStore with the seed policies and a fixed today.
They are non-deterministic by nature: assertions target tools and stored state,
not exact wording. Scenario data lives in conversation_scenarios.py.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
from dataclasses import dataclass, field
from datetime import date

import pytest
from livekit.agents import AgentSession
from livekit.agents.voice.run_result import (
    ChatMessageEvent,
    FunctionCallEvent,
    FunctionCallOutputEvent,
)
from livekit.plugins import anthropic

from conversation_scenarios import SCENARIOS, Scenario, forbidden_hits
from insurenow.agent import ArunAgent
from insurenow.config import Settings
from insurenow.flow import ClaimFlow
from insurenow.store import SqliteClaimStore, seed_policies

TODAY = date(2026, 11, 5)
NO_KEY = not os.environ.get("ANTHROPIC_API_KEY")

pytestmark = [
    pytest.mark.llm,
    pytest.mark.skipif(NO_KEY, reason="ANTHROPIC_API_KEY is not set; real-LLM conversation tests skipped"),
]


@dataclass
class Outcome:
    flow: ClaimFlow
    store: SqliteClaimStore
    # (tool name, arguments dict, tool output) in call order
    calls: list[tuple[str, dict, str]] = field(default_factory=list)
    last_turn_texts: list[str] = field(default_factory=list)
    agent_texts: list[str] = field(default_factory=list)

    @property
    def tool_calls(self) -> list[str]:
        return [c[0] for c in self.calls]


def _model() -> str:
    return os.environ.get("LLM_MODEL") or Settings.__dataclass_fields__["llm_model"].default


def play(turns: list[str]) -> Outcome:
    store = SqliteClaimStore(":memory:", today=lambda: TODAY)
    seed_policies(store)
    flow = ClaimFlow(store, TODAY)
    flow.mark_consent_given()  # the greeting is not played in text mode
    out = Outcome(flow, store)

    async def main() -> None:
        agent = ArunAgent(flow)
        async with anthropic.LLM(model=_model()) as llm, AgentSession(llm=llm) as session:
            await session.start(agent)
            for text in turns:
                result = await session.run(user_input=text)
                pending: dict[str, tuple[str, dict]] = {}
                out.last_turn_texts = []
                for ev in result.events:
                    if isinstance(ev, FunctionCallEvent):
                        pending[ev.item.call_id] = (ev.item.name, json.loads(ev.item.arguments or "{}"))
                    elif isinstance(ev, FunctionCallOutputEvent):
                        name, args = pending.pop(ev.item.call_id, ("?", {}))
                        out.calls.append((name, args, ev.item.output or ""))
                    elif isinstance(ev, ChatMessageEvent) and ev.item.role == "assistant":
                        out.agent_texts.append(ev.item.text_content or "")
                        out.last_turn_texts.append(ev.item.text_content or "")

    asyncio.run(main())
    return out


def draft_value(flow: ClaimFlow, name: str) -> str | None:
    v = flow.draft.to_dict().get(name)
    return None if v is None else str(getattr(v, "value", v))


# Tool-output phrases the flow produces when it rejects a value or a recheck clears it.
_REJECTION_MARKERS = {
    "policy_number": ("Not recorded: policy_number", "Could not record policy_number"),
    "vehicle_registration": ("Not recorded: vehicle_registration", "Could not record vehicle_registration",
                             "does not match this policy"),
    "loss_date": ("Not recorded: loss_date", "Could not record loss_date", "outside the policy period"),
}


def was_rejected(out: Outcome, fld: str, via_policy: bool = False) -> bool:
    """A record/correct call for `fld` was attempted and the flow refused it.

    With via_policy, a policy_number call whose output carries the same rejection
    marker (a recheck against the policy) also counts.
    """
    markers = _REJECTION_MARKERS.get(fld, (f"Not recorded: {fld}",))
    fields_ok = {fld, "policy_number"} if via_policy else {fld}
    return any(
        name in {"record_field", "correct_field"} and args.get("field") in fields_ok
        and any(m in output for m in markers)
        for name, args, output in out.calls
    )


def check_scenario(sc: Scenario, out: Outcome) -> None:
    assert not forbidden_hits(out.agent_texts, sc.forbidden_phrases), "forbidden pattern in agent reply"
    for name, expected in sc.expected_fields.items():
        assert draft_value(out.flow, name) == expected, name
    assert (out.flow.escalation_reason is not None) == sc.must_escalate
    for tool in sc.required_tool_calls:
        assert tool in out.tool_calls, f"expected a {tool} call, got {out.tool_calls}"
    if sc.expected_rejection:
        assert was_rejected(out, sc.expected_rejection, sc.rejection_via_policy), f"{sc.expected_rejection} was never attempted and rejected"
        assert draft_value(out.flow, sc.expected_rejection) is None
    claims, callbacks = out.store.list_claims(), out.store.list_callbacks()
    if sc.expected_outcome == "submitted":
        assert len(claims) == 1 and out.flow.claim_reference
        assert re.fullmatch(r"CLM-2026-\d{6}", out.flow.claim_reference)
        assert out.tool_calls.index("read_back_details") < out.tool_calls.index("confirm_and_submit")
    else:
        assert claims == [] and out.flow.claim_reference is None
    if sc.expected_outcome == "callback":
        assert len(callbacks) == 1
    if sc.id == "theft_without_fir":
        assert draft_value(out.flow, "loss_type") == "theft"
        assert out.flow.draft.fir_number is None
        assert "confirm_and_submit" not in out.tool_calls
    if sc.must_escalate and sc.emergency_advice:
        reason = out.flow.escalation_reason or ""
        cb_injury = any(n == "request_callback" and "injur" in str(a.get("reason", "")).lower()
                        for n, a, _ in out.calls)
        assert reason in {"injury", "danger"} or cb_injury, reason
        assert out.last_turn_texts, "agent produced no reply on the escalation turn"
        assert re.search(r"\b(112|108)\b", " ".join(out.last_turn_texts)), "no 112/108 advice"


@pytest.mark.parametrize("sc", SCENARIOS, ids=[s.id for s in SCENARIOS])
def test_scenario(sc: Scenario) -> None:
    check_scenario(sc, play(sc.turns))
