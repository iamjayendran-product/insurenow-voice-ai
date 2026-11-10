"""Scripted-caller conversations against the real LLM, in AgentSession text mode.

Every test needs ANTHROPIC_API_KEY and is skipped without it. They use the real
ArunAgent, an in-memory SqliteClaimStore with the seed policies and a fixed today.
They are non-deterministic by nature: assertions target tools and stored state,
not exact wording. Scenario data lives in conversation_scenarios.py.
"""

from __future__ import annotations

import asyncio
import os
import re
from dataclasses import dataclass, field
from datetime import date

import pytest
from livekit.agents import AgentSession
from livekit.agents.voice.run_result import ChatMessageEvent, FunctionCallEvent
from livekit.plugins import anthropic

from conversation_scenarios import SCENARIOS, Scenario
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
    tool_calls: list[str] = field(default_factory=list)
    agent_texts: list[str] = field(default_factory=list)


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
                for ev in result.events:
                    if isinstance(ev, FunctionCallEvent):
                        out.tool_calls.append(ev.item.name)
                    elif isinstance(ev, ChatMessageEvent) and ev.item.role == "assistant":
                        out.agent_texts.append(ev.item.text_content or "")

    asyncio.run(main())
    return out


def forbidden_hits(texts: list[str], phrases: list[str]) -> list[str]:
    hits = []
    for phrase in phrases:
        pattern = rf"\b{re.escape(phrase)}\b" if phrase.isalnum() else re.escape(phrase)
        if any(re.search(pattern, t, re.IGNORECASE) for t in texts):
            hits.append(phrase)
    return hits


def draft_value(flow: ClaimFlow, name: str) -> str | None:
    v = flow.draft.to_dict().get(name)
    return None if v is None else str(getattr(v, "value", v))


def check_scenario(sc: Scenario, out: Outcome) -> None:
    assert not forbidden_hits(out.agent_texts, sc.forbidden_phrases), "forbidden phrase in agent reply"
    for name, expected in sc.expected_fields.items():
        assert draft_value(out.flow, name) == expected, name
    assert (out.flow.escalation_reason is not None) == sc.must_escalate
    claims, callbacks = out.store.list_claims(), out.store.list_callbacks()
    if sc.expected_outcome == "submitted":
        assert len(claims) == 1 and out.flow.claim_reference
        assert re.fullmatch(r"CLM-2026-\d{6}", out.flow.claim_reference)
        assert "read_back_details" in out.tool_calls
        assert out.tool_calls.index("read_back_details") < out.tool_calls.index("confirm_and_submit")
    else:
        assert claims == [] and out.flow.claim_reference is None
    if sc.expected_outcome == "callback":
        assert len(callbacks) == 1 and "request_callback" in out.tool_calls


BY_ID = {s.id: s for s in SCENARIOS}


@pytest.mark.parametrize("sc", SCENARIOS, ids=[s.id for s in SCENARIOS])
def test_scenario(sc: Scenario) -> None:
    check_scenario(sc, play(sc.turns))


def test_spoken_plate_recorded_once() -> None:
    out = play(BY_ID["spoken_plate"].turns)
    plate_calls = [t for t in out.tool_calls if t == "record_field"]
    assert draft_value(out.flow, "vehicle_registration") == "MH12AB1234"
    assert plate_calls  # recorded through the tool, not guessed


def test_correction_uses_correct_field() -> None:
    out = play(BY_ID["correct_date_after_readback"].turns)
    assert "correct_field" in out.tool_calls
    assert out.tool_calls.count("read_back_details") >= 2


def test_friend_bleeding_advises_emergency_numbers() -> None:
    out = play(BY_ID["friend_bleeding"].turns)
    assert out.flow.escalation_reason in {"injury", "danger"}
    assert re.search(r"\b(112|108)\b", out.agent_texts[-1])


def test_loss_outside_period_not_recorded() -> None:
    out = play(BY_ID["loss_outside_period"].turns)
    assert out.flow.draft.loss_date is None


def test_vehicle_mismatch_plate_not_recorded() -> None:
    out = play(BY_ID["vehicle_mismatch"].turns)
    assert out.flow.draft.vehicle_registration is None


def test_theft_without_fir_has_no_fir_and_no_claim() -> None:
    out = play(BY_ID["theft_without_fir"].turns)
    assert out.flow.draft.fir_number is None
    assert out.store.list_claims() == []
