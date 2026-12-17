"""Offline tests for the David agent: tools, state publishing, prompt rules, session factory.

No network and no API keys: tools are invoked directly on the bound FunctionTool
(livekit-agents 1.8.11 binds @function_tool methods to the instance, and calling
the bound tool runs the coroutine), and plugin construction uses dummy keys.
"""

import asyncio
import json
import re
from datetime import date

import pytest

from insurenow.agent import GREETING, SYSTEM_PROMPT, DavidAgent, build_session, state_snapshot
from insurenow.config import Settings
from insurenow.flow import ClaimFlow, Step
from insurenow.store import SqliteClaimStore, seed_policies
from insurenow.validators import validate_registration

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

SNAPSHOT_KEYS = {"type", "step", "draft", "escalation_reason", "claim_reference", "last_result"}


def run(coro):
    return asyncio.run(coro)


@pytest.fixture
def flow():
    store = SqliteClaimStore(":memory:", today=lambda: TODAY)
    seed_policies(store)
    f = ClaimFlow(store, TODAY)
    f.mark_consent_given()
    return f


@pytest.fixture
def published():
    return []


@pytest.fixture
def agent(flow, published):
    return DavidAgent(flow, publish_state=published.append)


def fill_via_tools(agent):
    for name, value in VALID.items():
        out = run(agent.record_field(name, value))
        assert isinstance(out, str)


# --- tools mutate the flow and return the hint -----------------------------


def test_record_field_ok_returns_hint_and_mutates(agent, flow):
    out = run(agent.record_field("injuries", "no"))
    assert flow.draft.injuries is False
    assert flow.current_step() is Step.POLICY
    assert flow.next_prompt_hint() in out


def test_record_field_failure_returns_reason_and_does_not_raise(agent, flow):
    run(agent.record_field("injuries", "no"))
    reason = validate_registration("not a plate").reason
    assert reason
    out = run(agent.record_field("vehicle_registration", "not a plate"))
    assert flow.draft.vehicle_registration is None
    assert reason in out
    assert "not recorded" in out.lower()


def test_record_unknown_field_is_model_only_instruction(agent, published):
    # The bound tool bypasses schema validation, so a bad name reaches the wrapper.
    out = run(agent.record_field("favourite_colour", "blue"))
    assert out.startswith("Internal:")
    assert "do not mention this to the caller" in out
    assert "vehicle_registration" in out and "injuries" in out
    assert published == []


def test_field_parameter_is_an_enum_in_the_tool_schema(agent):
    from livekit.agents.llm import utils

    for tool in (agent.record_field, agent.correct_field):
        schema = utils.build_strict_openai_schema(tool)
        enum = schema["function"]["parameters"]["properties"]["field"]["enum"]
        assert "vehicle_registration" in enum and "garage_preference" in enum
        assert "favourite_colour" not in enum


def test_ok_record_frames_one_question(agent):
    out = run(agent.record_field("injuries", "no"))
    assert "Ask only about the first item below, one question, then wait" in out


def test_third_bad_registration_escalates_without_ask_again(agent, flow):
    run(agent.record_field("injuries", "no"))
    for _ in range(2):
        out = run(agent.record_field("vehicle_registration", "not a plate"))
        assert "ask again" in out.lower()
    out = run(agent.record_field("vehicle_registration", "not a plate"))
    assert flow.current_step() is Step.ESCALATED
    assert "ask again" not in out.lower()
    assert out.startswith(flow.next_prompt_hint())
    assert "request_callback" in out


def test_second_unclear_injuries_answer_escalates_with_emergency_advice_first(agent, flow):
    first = run(agent.record_field("injuries", "hmm"))
    assert "ask again" in first.lower()
    out = run(agent.record_field("injuries", "hmm"))
    assert flow.escalation_reason == "injury"
    assert "ask again" not in out.lower()
    assert out.startswith("First advise calling 112")
    assert "108" in out


def test_injury_yes_leads_with_emergency_advice(agent, flow):
    out = run(agent.record_field("injuries", "yes, my friend is hurt"))
    assert flow.escalation_reason == "injury"
    assert out.startswith("First advise calling 112")


def test_correct_field_changes_value(agent, flow):
    run(agent.record_field("caller_name", "Rajesh Kumar"))
    out = run(agent.correct_field("caller_name", "Rajesh K Kumar"))
    assert flow.draft.caller_name == "Rajesh K Kumar"
    assert isinstance(out, str) and out


def test_confirm_before_read_back_is_returned_as_instruction(agent, flow):
    fill_via_tools(agent)
    assert flow.current_step() is Step.CONFIRM
    out = run(agent.confirm_and_submit())
    assert "read_back" in out
    assert flow.claim_reference is None


def test_confirm_too_early_is_returned_as_instruction(agent, flow):
    out = run(agent.confirm_and_submit())
    assert "Cannot submit" in out
    assert flow.claim_reference is None


def test_read_back_too_early_is_returned_as_instruction(agent):
    out = run(agent.read_back_details())
    assert "CONFIRM" in out


def test_full_happy_path_submits(agent, flow):
    fill_via_tools(agent)
    rb = run(agent.read_back_details())
    assert "Here is what I have" in rb
    assert "confirm" in rb.lower()
    out = run(agent.confirm_and_submit())
    assert flow.claim_reference is not None
    assert flow.claim_reference in out
    assert flow.current_step() is Step.DONE


def test_report_danger_escalates_and_mentions_emergency_numbers(agent, flow):
    out = run(agent.report_danger("car on fire on the highway"))
    assert flow.escalation_reason == "danger"
    assert flow.current_step() is Step.ESCALATED
    assert out.count("112") == 1 and out.count("108") == 1


def test_request_callback_books_and_bad_phone_is_instruction(agent, flow):
    bad = run(agent.request_callback("caller_request", "after 5 pm", "12"))
    assert flow.callback_id is None
    assert "not booked" in bad.lower()
    ok = run(agent.request_callback("caller_request", "after 5 pm", "9876543210"))
    assert flow.callback_id is not None
    assert flow.callback_id in ok


def test_publisher_errors_do_not_reach_the_llm(flow):
    def boom(_payload):
        raise RuntimeError("room gone")

    agent = DavidAgent(flow, publish_state=boom)
    out = run(agent.record_field("injuries", "no"))
    assert flow.draft.injuries is False
    assert isinstance(out, str)


def test_async_publisher_is_awaited(flow):
    got = []

    async def pub(payload):
        got.append(payload)

    agent = DavidAgent(flow, publish_state=pub)
    run(agent.record_field("injuries", "no"))
    assert len(got) == 1


def test_default_publisher_is_noop(flow):
    agent = DavidAgent(flow)
    assert isinstance(run(agent.record_field("injuries", "no")), str)


# --- state publishing ------------------------------------------------------


def test_publish_after_every_state_change(agent, published):
    run(agent.record_field("injuries", "no"))
    run(agent.record_field("vehicle_registration", "not a plate"))
    run(agent.correct_field("injuries", "no"))
    run(agent.report_danger("smoke"))
    run(agent.request_callback("danger", "now", "9876543210"))
    assert len(published) == 5
    for p in published:
        assert SNAPSHOT_KEYS <= set(p)
        assert p["type"] == "claim_state"
        json.dumps(p)  # JSON-serialisable
    assert published[0]["last_result"] == {"field": "injuries", "ok": True, "reason": None}
    assert published[1]["last_result"]["ok"] is False
    assert published[1]["last_result"]["field"] == "vehicle_registration"
    assert published[3]["escalation_reason"] == "danger"
    assert published[3]["step"] == "ESCALATED"


def test_publish_on_submit_has_reference(agent, flow, published):
    fill_via_tools(agent)
    run(agent.read_back_details())
    run(agent.confirm_and_submit())
    last = published[-1]
    assert last["claim_reference"] == flow.claim_reference
    assert last["step"] == "DONE"
    assert last["draft"]["loss_type"] == "own_damage"
    json.dumps(last)


def test_state_snapshot_is_pure_and_json_safe(flow):
    flow.record("loss_type", "theft")
    snap = state_snapshot(flow)
    assert SNAPSHOT_KEYS <= set(snap)
    assert snap["step"] == flow.current_step().name
    assert snap["draft"]["loss_type"] == "theft"
    assert snap["last_result"] is None
    assert json.loads(json.dumps(snap)) == snap


# --- prompt and greeting ---------------------------------------------------


def test_system_prompt_rules():
    p = SYSTEM_PROMPT
    for phrase in ("David, InsureNow's AI assistant", "112", "108", "read_back_details",
                   "confirm_and_submit", "one question at a time", "record_field",
                   "correct_field", "report_danger", "request_callback",
                   "character by character", "English"):
        assert phrase in p, phrase
    assert "NEVER state or guess a premium, coverage decision, claim approval, payout amount" in p
    # "payout" appears only inside that prohibition
    assert p.count("payout") == 1
    for word in ("OTP", "PAN", "Aadhaar"):
        assert word in p
    assert "record injuries with record_field(field='injuries', ...)" in p
    assert "use report_danger only for other dangers (fire, threats, unsafe location)" in p


_MONEY = re.compile(r"premium|payout|approved|rupees|₹|within \d+ days", re.IGNORECASE)
# The only sanctioned money-adjacent wording in tool output: the DONE hint's prohibition.
_DONE_PROHIBITION = "Make no promises about the claim outcome, money or timelines."


def _assert_no_money_talk(out):
    assert not _MONEY.search(out.replace(_DONE_PROHIBITION, "")), out


def test_tool_outputs_never_promise_money(flow, published):
    agent = DavidAgent(flow, publish_state=published.append)
    outs = [run(agent.record_field(n, v)) for n, v in VALID.items()]
    outs.append(run(agent.confirm_and_submit()))  # refused before read-back
    outs.append(run(agent.read_back_details()))
    done = run(agent.confirm_and_submit())
    assert _DONE_PROHIBITION in done
    outs.append(done)
    for out in outs:
        _assert_no_money_talk(out)


@pytest.mark.parametrize("path", ["danger", "injury", "validation", "callback"])
def test_escalation_outputs_never_promise_money(flow, path):
    agent = DavidAgent(flow)
    if path == "danger":
        outs = [run(agent.report_danger("fire"))]
    elif path == "injury":
        outs = [run(agent.record_field("injuries", "yes someone is hurt"))]
    elif path == "validation":
        run(agent.record_field("injuries", "no"))
        outs = [run(agent.record_field("vehicle_registration", "bad")) for _ in range(3)]
    else:
        outs = [run(agent.request_callback("out_of_scope", "after 5 pm", "9876543210"))]
    outs.append(run(agent.request_callback("caller_request", "now", "9876543210")))
    for out in outs:
        _assert_no_money_talk(out)


def test_greeting():
    assert "David" in GREETING and "InsureNow" in GREETING
    low = GREETING.lower()
    assert "audio" not in low and "saved" not in low      # no recording notice in the opening
    assert "injured" in low and "danger" in low
    assert GREETING.rstrip().endswith("?")
    assert len(GREETING.split()) <= 45


def test_agent_uses_system_prompt(agent):
    assert agent.instructions == SYSTEM_PROMPT
    names = {t.info.name for t in agent.tools}
    assert names == {"record_field", "correct_field", "report_danger", "request_callback",
                     "read_back_details", "confirm_and_submit", "skip_field", "skip_optional_details"}
    for t in agent.tools:
        assert t.info.description and len(t.info.description) > 20


# --- session factory -------------------------------------------------------


def _settings(**kw):
    return Settings(livekit_url="wss://x", livekit_api_key="k", livekit_api_secret="s", **kw)


@pytest.mark.parametrize("kw", [{"stt_provider": "whisper"}, {"tts_provider": "polly"}])
def test_build_session_unknown_provider(kw):
    with pytest.raises(ValueError) as e:
        build_session(_settings(**kw), vad=object(), turn_detector=None)
    msg = str(e.value)
    assert "deepgram" in msg or "cartesia" in msg


def test_build_session_constructs_offline(monkeypatch):
    monkeypatch.setenv("DEEPGRAM_API_KEY", "dummy")
    monkeypatch.setenv("CARTESIA_API_KEY", "dummy")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "dummy")
    from livekit.agents import AgentSession

    async def make():
        # The English turn detector needs a running job (inference executor) and
        # downloaded weights, so a stand-in is injected here; vad loads for real.
        sentinel = object()
        return build_session(_settings(), turn_detector=sentinel), sentinel

    session, sentinel = run(make())
    assert isinstance(session, AgentSession)
    assert session.turn_detection is sentinel
    assert session.options.endpointing["min_delay"] == 0.3
    assert session.llm.model == "claude-haiku-5-5"


def test_vendor_names_stay_out_of_worker():
    from pathlib import Path

    import insurenow.agent as agent_mod

    src = Path(agent_mod.__file__).with_name("worker.py").read_text().lower()
    for vendor in ("silero", "deepgram", "cartesia", "anthropic"):
        assert vendor not in src, vendor
    assert callable(agent_mod.load_vad)


# --- telemetry wiring ----------------------------------------------------------


class FakeSession:
    def __init__(self):
        self.handlers = {}

    def on(self, event, callback=None):
        self.handlers.setdefault(event, []).append(callback)
        return callback

    def fire(self, event, arg):
        for cb in self.handlers.get(event, []):
            cb(arg)


@pytest.fixture
def tele():
    from insurenow.telemetry import MemorySink

    store = SqliteClaimStore(":memory:", today=lambda: TODAY)
    seed_policies(store)
    sink = MemorySink()
    f = ClaimFlow(store, TODAY, sink=sink, call_id="call_agent")
    f.start_call(model="m")
    f.mark_consent_given()
    return f, sink


def test_tools_publish_and_emit_events_with_memory_sink(tele):
    flow, sink = tele
    published = []
    agent = DavidAgent(flow, publish_state=published.append)
    fill_via_tools(agent)
    run(agent.read_back_details())
    run(agent.confirm_and_submit())
    assert published and published[-1]["claim_reference"] == flow.claim_reference
    types = [e.type for e in sink.events]
    assert "field_recorded" in types and "claim_submitted" in types
    assert all(e.call_id == "call_agent" for e in sink.events)
    blob = json.dumps([e.to_dict() for e in sink.events])
    assert "9876543210" not in blob and "MH12AB1234" not in blob


class FakeSpeech:
    def __init__(self, id_, items=(), interrupted=False):
        self.id = id_
        self.chat_items = list(items)
        self.interrupted = interrupted
        self._cbs = []

    def add_done_callback(self, cb):
        self._cbs.append(cb)

    def finish(self):
        for cb in self._cbs:
            cb(self)


def _speech_created(session, handle, source="generate_reply"):
    from types import SimpleNamespace

    session.fire("speech_created", SimpleNamespace(speech_handle=handle, source=source, user_initiated=True))


def _components(session, sid):
    from types import SimpleNamespace

    from livekit.agents.metrics import EOUMetrics, LLMMetrics, TTSMetrics

    for m in (
        EOUMetrics(timestamp=1.0, end_of_utterance_delay=0.5, transcription_delay=0.1,
                   on_user_turn_completed_delay=0.0, speech_id=sid),
        LLMMetrics(label="l", request_id="r", timestamp=1.0, duration=1.0, ttft=0.4, cancelled=False,
                   completion_tokens=3, prompt_tokens=7, prompt_cached_tokens=0, total_tokens=10,
                   tokens_per_second=1.0, speech_id=sid),
        TTSMetrics(label="t", request_id="r2", timestamp=1.0, ttfb=0.3, duration=1.0, audio_duration=1.0,
                   cancelled=False, characters_count=5, streamed=True, speech_id=sid),
    ):
        session.fire("metrics_collected", SimpleNamespace(metrics=m))


def test_attach_session_telemetry_maps_metrics_transcripts_and_close(tele):
    from types import SimpleNamespace

    from livekit.agents.llm import ChatMessage

    from insurenow.agent import attach_session_telemetry

    flow, sink = tele
    session = FakeSession()
    attach_session_telemetry(session, flow, model="claude-test")
    tool_call = SimpleNamespace(type="function_call")
    first = ChatMessage(role="assistant", content=["one moment"], metrics={"e2e_latency": 1.5})
    later = ChatMessage(role="assistant", content=["done"], metrics={"e2e_latency": 4.0})
    handle = FakeSpeech("speech_1", items=[tool_call, first, later])
    _speech_created(session, handle)
    _components(session, "speech_1")
    handle.finish()
    handle.finish()  # duplicate done: still one summary
    greeting = FakeSpeech("speech_0")
    _speech_created(session, greeting, source="say")
    greeting.finish()
    session.fire("user_input_transcribed", SimpleNamespace(transcript="my friend is bleeding", is_final=False))
    session.fire("user_input_transcribed", SimpleNamespace(transcript="my friend is bleeding", is_final=True))
    session.fire("user_input_transcribed", SimpleNamespace(transcript="no one is hurt", is_final=True))
    session.fire("close", SimpleNamespace(reason="participant_disconnected", error=None))
    session.fire("close", SimpleNamespace(reason="participant_disconnected", error=None))

    by_type = {}
    for e in sink.events:
        by_type.setdefault(e.type, []).append(e)
    turns = {e.data["speech_id"]: e.data for e in by_type["turn_metrics"] if e.data["kind"] == "turn"}
    assert set(turns) == {"speech_1", "speech_0"}
    assert turns["speech_1"]["response_latency_ms"] == pytest.approx(1500.0)
    assert turns["speech_1"]["latency_source"] == "e2e" and turns["speech_1"]["spoke"] is True
    assert turns["speech_0"]["source"] == "say" and turns["speech_0"]["response_latency_ms"] is None
    assert by_type["llm_usage"][0].data["model"] == "claude-test"
    assert len(by_type["danger_signal"]) == 1 and by_type["danger_signal"][0].data == {}
    assert len(by_type["call_ended"]) == 1
    blob = json.dumps([e.to_dict() for e in sink.events])
    assert "bleeding" not in blob and "one moment" not in blob


def test_attach_session_telemetry_survives_malformed_events_and_keeps_emitting(tele):
    from types import SimpleNamespace

    from insurenow.agent import attach_session_telemetry

    flow, sink = tele
    session = FakeSession()
    attach_session_telemetry(session, flow, model=None)
    before = len(sink.events)
    session.fire("metrics_collected", SimpleNamespace(metrics=object()))
    session.fire("metrics_collected", SimpleNamespace())
    session.fire("user_input_transcribed", SimpleNamespace())
    session.fire("speech_created", SimpleNamespace())
    assert len(sink.events) == before  # nothing emitted for malformed input
    _components(session, "s9")
    session.fire("user_input_transcribed", SimpleNamespace(transcript="he is injured", is_final=True))
    kinds = [e.data.get("kind") for e in sink.events[before:] if e.type == "turn_metrics"]
    assert kinds == ["eou", "llm", "tts"]
    assert [e.type for e in sink.events].count("danger_signal") == 1


def test_request_callback_reason_is_a_closed_enum(agent):
    from livekit.agents.llm import utils

    from insurenow.flow import ESCALATION_REASONS

    schema = utils.build_strict_openai_schema(agent.request_callback)
    enum = set(schema["function"]["parameters"]["properties"]["reason"]["enum"])
    assert enum <= ESCALATION_REASONS and {"caller_request", "distressed", "other"} <= enum


class _FakeContent:
    def __init__(self):
        self.rows = []

    def message(self, role, kind, text, data=None):
        self.rows.append((role, kind, text, data))


def test_conversation_items_are_recorded_as_content(tele):
    from types import SimpleNamespace

    from livekit.agents.llm import ChatMessage, FunctionCall, FunctionCallOutput

    from insurenow.agent import SYSTEM_PROMPT, attach_session_telemetry

    flow, sink = tele
    content = _FakeContent()
    session = FakeSession()
    attach_session_telemetry(session, flow, model="m", content=content)
    session.fire("conversation_item_added", SimpleNamespace(item=ChatMessage(role="user", content=["my plate is MH12AB1234"])))
    session.fire("conversation_item_added", SimpleNamespace(item=ChatMessage(role="assistant", content=["Got it."])))
    session.fire("conversation_item_added", SimpleNamespace(item=SimpleNamespace(type="agent_handoff")))
    session.fire("conversation_item_added", SimpleNamespace())  # malformed: ignored
    # livekit 1.8.11 never emits tool items on conversation_item_added: they arrive here
    session.fire("function_tools_executed", SimpleNamespace(
        function_calls=[FunctionCall(call_id="c1", name="record_field", arguments='{"field": "x"}')],
        function_call_outputs=[FunctionCallOutput(call_id="c1", name="record_field", output="ok", is_error=False)]))
    session.fire("function_tools_executed", SimpleNamespace())  # malformed: ignored
    assert content.rows == [
        ("system", "system", SYSTEM_PROMPT, None),
        ("user", "message", "my plate is MH12AB1234", None),
        ("assistant", "message", "Got it.", None),
        ("assistant", "tool_call", "record_field", {"arguments": '{"field": "x"}', "call_id": "c1"}),
        ("tool", "tool_result", "ok", {"name": "record_field", "call_id": "c1", "is_error": False}),
    ]
    assert "MH12AB1234" not in repr([e.to_dict() for e in sink.events])  # never into events


def test_greeting_has_no_recording_notice():
    from insurenow.agent import GREETING

    low = GREETING.lower()
    assert "audio" not in low and "recording" not in low and "saved" not in low


def test_endpointing_wait_is_shortened_and_configurable(monkeypatch):
    from insurenow.config import load_settings

    base = {"LIVEKIT_URL": "wss://x", "LIVEKIT_API_KEY": "k", "LIVEKIT_API_SECRET": "s"}
    assert load_settings({**base}).endpointing_min_delay == 0.3
    assert load_settings({**base, "ENDPOINTING_MIN_DELAY": "0.45"}).endpointing_min_delay == 0.45
    assert load_settings({**base, "ENDPOINTING_MIN_DELAY": "0"}).endpointing_min_delay == 0.1   # clamped
    with pytest.raises(ValueError):
        load_settings({**base, "ENDPOINTING_MIN_DELAY": "fast"})


def test_prompt_has_david_acknowledge_before_saving():
    low = SYSTEM_PROMPT.lower()
    assert "before you call record_field" in low and "acknowledgement" in low


def test_vad_silence_timer_is_lowered_and_configurable(monkeypatch):
    from insurenow.config import load_settings

    base = {"LIVEKIT_URL": "wss://x", "LIVEKIT_API_KEY": "k", "LIVEKIT_API_SECRET": "s"}
    assert load_settings(base).vad_min_silence == 0.3
    assert load_settings({**base, "VAD_MIN_SILENCE": "0.45"}).vad_min_silence == 0.45
    seen = {}
    import insurenow.agent as agent_mod
    monkeypatch.setattr(agent_mod.silero.VAD, "load", lambda **kw: seen.update(kw) or object())
    agent_mod.load_vad(0.3)
    assert seen == {"min_silence_duration": 0.3}


def test_deepgram_can_be_the_voice(monkeypatch):
    monkeypatch.setenv("DEEPGRAM_API_KEY", "dummy")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "dummy")
    monkeypatch.delenv("CARTESIA_API_KEY", raising=False)   # not needed when Cartesia is not the voice
    from insurenow.config import load_settings

    base = {"LIVEKIT_URL": "wss://x", "LIVEKIT_API_KEY": "k", "LIVEKIT_API_SECRET": "s"}
    s = load_settings({**base, "TTS_PROVIDER": "deepgram"})
    assert s.deepgram_tts_model == "aura-2-apollo-en"
    assert load_settings({**base, "TTS_PROVIDER": "deepgram", "DEEPGRAM_TTS_MODEL": "aura-2-zeus-en"}
                         ).deepgram_tts_model == "aura-2-zeus-en"

    async def make():
        return build_session(s, vad=object(), turn_detector=object())

    session = run(make())
    assert type(session.tts).__module__.startswith("livekit.plugins.deepgram")
    assert session.tts.model == "aura-2-apollo-en"
