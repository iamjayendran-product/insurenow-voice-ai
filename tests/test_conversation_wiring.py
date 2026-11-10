"""Offline end-to-end wiring tests: the real AgentSession text-mode machinery with a
scripted fake LLM (no network, no keys).

Proves: user_input -> LLM tool call -> ArunAgent tool -> ClaimFlow mutation ->
state publish, a tool error path that returns an instruction and lets the session
continue, and that no greeting is needed in text mode. The fake LLM emits fixed
tool calls; it does not test model behaviour (see test_conversation.py for that).
"""

from __future__ import annotations

import asyncio
import json
from datetime import date

import pytest
from livekit.agents import AgentSession, llm
from livekit.agents.llm import ChatChunk, ChoiceDelta, FunctionToolCall
from livekit.agents.types import DEFAULT_API_CONNECT_OPTIONS

from insurenow.agent import ArunAgent
from insurenow.flow import ClaimFlow, Step
from insurenow.store import SqliteClaimStore, seed_policies

TODAY = date(2026, 11, 5)

# A step is either text, or a list of (tool_name, args) calls.
Step_ = "str | list[tuple[str, dict]]"


class _ScriptedStream(llm.LLMStream):
    def __init__(self, fake: "ScriptedLLM", **kw) -> None:
        super().__init__(fake, **kw)
        self._fake = fake

    async def _run(self) -> None:
        step = self._fake.next_step(self._chat_ctx)
        n = self._fake.calls
        if isinstance(step, str):
            self._event_ch.send_nowait(
                ChatChunk(id=f"c{n}", delta=ChoiceDelta(role="assistant", content=step)))
            return
        calls = [
            FunctionToolCall(name=name, arguments=json.dumps(args), call_id=f"call_{n}_{i}")
            for i, (name, args) in enumerate(step)
        ]
        self._event_ch.send_nowait(
            ChatChunk(id=f"c{n}", delta=ChoiceDelta(role="assistant", tool_calls=calls)))


class ScriptedLLM(llm.LLM):
    """Returns the scripted steps in order, one per LLM request.

    A request that follows a tool result is a new request, so a script for one
    user turn is [tool-call step, ..., final text step].
    """

    def __init__(self, steps: list) -> None:
        super().__init__()
        self._steps = list(steps)
        self.calls = 0

    def next_step(self, _chat_ctx):
        step = self._steps[self.calls] if self.calls < len(self._steps) else "Okay."
        self.calls += 1
        return step

    def chat(self, *, chat_ctx, tools=None, conn_options=DEFAULT_API_CONNECT_OPTIONS,
             parallel_tool_calls=None, tool_choice=None, extra_kwargs=None):
        return _ScriptedStream(self, chat_ctx=chat_ctx, tools=tools or [], conn_options=conn_options)


@pytest.fixture
def flow():
    store = SqliteClaimStore(":memory:", today=lambda: TODAY)
    seed_policies(store)
    f = ClaimFlow(store, TODAY)
    f.mark_consent_given()  # in the worker this follows the greeting; not needed in text mode
    return f


def drive(flow, steps, user_inputs):
    """Run each user input through a real AgentSession; return (published, results)."""
    published: list[dict] = []
    results = []

    async def main():
        fake = ScriptedLLM(steps)
        agent = ArunAgent(flow, publish_state=published.append)
        async with AgentSession(llm=fake) as session:
            await session.start(agent)
            for text in user_inputs:
                results.append(await session.run(user_input=text))

    asyncio.run(main())
    return published, results


def test_user_input_to_tool_to_flow_to_publish(flow):
    steps = [
        [("record_field", {"field": "injuries", "value": "no"})],
        "Thank you. What is your policy number?",
    ]
    published, results = drive(flow, steps, ["No, nobody is hurt."])

    ev = results[0].expect
    ev.next_event().is_function_call(name="record_field",
                                     arguments={"field": "injuries", "value": "no"})
    out = ev.next_event(type="function_call_output")
    assert "Recorded injuries" in out.event().item.output
    ev.next_event().is_message(role="assistant")
    ev.no_more_events()

    assert flow.draft.injuries is False
    assert flow.current_step() is Step.POLICY
    assert published and published[-1]["draft"]["injuries"] is False
    assert published[-1]["step"] == "POLICY"
    assert published[-1]["last_result"]["field"] == "injuries"


def test_tool_error_returns_instruction_and_session_continues(flow):
    steps = [
        [("record_field", {"field": "injuries", "value": "no"})],
        "What is your vehicle registration?",
        [("record_field", {"field": "vehicle_registration", "value": "not a plate"})],
        "Sorry, could you say the registration again?",
        [("record_field", {"field": "vehicle_registration", "value": "M H one two A B one two three four"})],
        "Thanks.",
    ]
    published, results = drive(flow, steps, ["No one is hurt.", "It is banana.", "M H 12 A B 1234"])

    # second turn: validation failure comes back as an instruction, not an error
    out = results[1].expect
    out.next_event().is_function_call(name="record_field")
    o = out.next_event(type="function_call_output").event().item
    assert not o.is_error
    assert "not recorded" in o.output.lower()
    assert flow.draft.vehicle_registration == "MH12AB1234"  # third turn still worked
    assert published[-1]["draft"]["vehicle_registration"] == "MH12AB1234"


def test_no_greeting_needed_in_text_mode(flow):
    # No greeting was spoken and no on_enter reply was generated: the first run is
    # the caller's own turn, and the only events are the scripted ones.
    published, results = drive(flow, ["Hello, how can I help?"], ["Hi, I need to report an accident."])
    results[0].expect.next_event().is_message(role="assistant")
    assert published == []  # nothing published until a tool changes state
