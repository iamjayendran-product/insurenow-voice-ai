"""David, the InsureNow claims voice agent: persona, LLM tools and the session factory.

The tools are thin wrappers over ClaimFlow. They return short plain-text
instructions for the LLM, never raise into the model, and publish the claim
state after every change for the browser panel. Nothing here logs field values
(they are PII); only exception types are logged.
"""

from __future__ import annotations

import inspect
import logging
from dataclasses import fields
from typing import Any, Awaitable, Callable, Literal

from livekit.agents import Agent, AgentSession, function_tool

# Vendor plugins are imported at module level on purpose: LiveKit plugins must
# register on the main process at startup (the turn detector's inference runner
# and `download-files` depend on it). Vendor names appear only here, in
# build_session, and in config.py.
from livekit.plugins import anthropic, cartesia, deepgram, silero
from livekit.plugins.turn_detector.english import EnglishModel

from insurenow.claim import OPTIONAL_FIELDS, ClaimDraft
from insurenow.config import Settings
from insurenow import telemetry as tm
from insurenow.flow import ESCALATION_REASONS, ClaimFlow, RecordResult, mentions_danger, wants_speed
from insurenow.telemetry import MetricsMapper, safe_emit

logger = logging.getLogger("insurenow.agent")

# Every ClaimDraft field is settable by the model (the same set ClaimFlow accepts).
FIELD_NAMES: tuple[str, ...] = tuple(f.name for f in fields(ClaimDraft))
# Built at runtime so the tool schema's `field` is an enum of exactly these names.
FieldName = Literal[FIELD_NAMES]  # type: ignore[valid-type]

OptionalFieldName = Literal[OPTIONAL_FIELDS]  # type: ignore[valid-type]

# Callback reasons the model may give: the closed escalation set minus
# "validation", which only the flow itself raises.
CALLBACK_REASONS: tuple[str, ...] = tuple(sorted(ESCALATION_REASONS - {"validation"}))
CallbackReason = Literal[CALLBACK_REASONS]  # type: ignore[valid-type]

STATE_TOPIC = "claim_state"

# Cartesia voice used for David: "Daniel - Modern Assistant", a clear male English voice.
# One-line swap after listening tests. Indian-accent male alternatives in the Cartesia
# library: "Rohan - Steady Communicator" (4877b818-c7fe-4c89-b1cf-eadf8e23da72),
# "Dev - Friendly Host" (910fb75e-1d20-4840-ac63-ac6b26a71bdc).
CARTESIA_VOICE_ID = "47c38ca4-5f35-497b-b1a3-415245fb35e1"
DEEPGRAM_MODEL = "nova-3"
DEEPGRAM_LANGUAGE = "en-IN"

SUPPORTED_STT = ("deepgram",)
SUPPORTED_TTS = ("cartesia", "deepgram")
# Deepgram Aura-2 voice for David when TTS_PROVIDER=deepgram: "Orion", a calm, professional male voice. Others: aura-2-apollo-en, aura-2-arcas-en, aura-2-zeus-en.
DEEPGRAM_TTS_MODEL = "aura-2-orion-en"

GREETING = (
    "Hello, this is David, InsureNow's AI assistant, here for your motor claim. "
    "First, is anyone injured or in danger right now?"
)

SYSTEM_PROMPT = """\
You are David, InsureNow's AI assistant, on a phone call with an InsureNow policyholder.

# Scope
- You only register motor-insurance claims (first notice of loss) for existing InsureNow policyholders.
- You speak English only. Indian English phrasing is fine.
- The caller is already verified. Never ask for an OTP, PAN, Aadhaar or card numbers. If the caller starts to share them, stop them politely and tell them not to share these.

# Voice and style
- Be warm, calm and professional.
- Use short sentences. This is spoken on the phone, so no lists, headings or symbols.
- Ask one question at a time, then wait for the answer.
- Never mention tools, functions or "the system" to the caller. Do not invent facts.

# How the call runs
- The greeting has already asked whether anyone is injured or in danger. Get a clear answer to that safety question first, before anything else.
- After the caller states any fact, call record_field immediately, once per fact. Callers often give several facts in one sentence: record each one. Never ask again for something already recorded.
- For yes/no questions (injuries, police informed, driver insured, vehicle drivable) pass just "yes" or "no" to record_field. For every other value (plates, numbers, dates, names, places) pass what the caller said exactly as heard, even if it looks wrong, short or unclear. Never judge such a value or re-ask on your own: the system validates it and tells you what to say. This also counts the caller's failed attempts.
- If record_field says the value was not recorded, tell the caller the reason in one sentence and ask again.
- Before you call record_field or correct_field, first say a very short acknowledgement of two or three words, such as "Got it.", "Okay.", "Thanks." or "Right.", and vary it. This is spoken while the detail is saved, so the caller is never left in silence. Say it once per turn, and never repeat it after the tool returns.
- Each tool result tells you what to ask next. Follow it.
- To find the caller's policy, any ONE of the policy number, the vehicle registration number or the mobile number is enough. Ask for just one, and never ask for the other two.
- The driver's name, licence number and whether the driver is insured, and the FIR number, are optional. Ask once. If the caller does not have it, does not know it or would rather give it later, call skip_field and move on without pressing. Everything else is required.
- If the caller says it is urgent, asks you to hurry or to speed up, call skip_optional_details at once, say briefly that you will be quick, and do not ask any optional detail. Then ask only for what is still required and submit.
- For any date, never ask for the year and never insist on it. The day and month are enough: pass what the caller said, and the system assumes the current year.
- If the caller changes something they already gave, call correct_field with the new value.
- Read vehicle registration plates, policy numbers and phone numbers back character by character, slowly.

# Confirmation and submission
- Before submitting you MUST call read_back_details, read the result to the caller, and ask for explicit confirmation that everything is correct.
- Only after the caller clearly confirms, call confirm_and_submit. If they change anything, correct it and read back again.
- After submission, give the claim reference slowly, character by character, and the next steps from the tool result.

# Things you must never do
- NEVER state or guess a premium, coverage decision, claim approval, payout amount or timeline of payment. If asked, say a claims officer will review the claim and respond.

# Safety and escalation
- If anyone is injured, record injuries with record_field(field='injuries', ...); use report_danger only for other dangers (fire, threats, unsafe location). In both cases advise calling 112 for police or emergency, and 108 for an ambulance. Then offer a callback.
- If the caller is angry or distressed, asks for a human, or wants anything outside claim registration (quotes, a new policy, billing, policy changes, claim status), offer a callback. Ask for their preferred time window and a phone number first, then call request_callback.
"""


# ---- state payload ----------------------------------------------------------


def _last_result_dict(result: RecordResult | None) -> dict | None:
    if result is None:
        return None
    return {"field": result.field, "ok": result.ok, "reason": result.reason}


def state_snapshot(flow: ClaimFlow, last_result: RecordResult | None = None) -> dict:
    """JSON-safe view of the claim for the browser panel (pure; no side effects)."""
    return {
        "type": STATE_TOPIC,
        "step": flow.current_step().name,
        "draft": flow.draft.to_dict(),
        "escalation_reason": flow.escalation_reason,
        "claim_reference": flow.claim_reference,
        "last_result": _last_result_dict(last_result),
    }


def _noop_publish(_payload: dict) -> None:
    return None


Publisher = Callable[[dict], "Awaitable[None] | None"]

_GENERIC_FAILURE = (
    "That could not be saved because of a technical problem. Apologise briefly and "
    "offer a callback: ask for a preferred time window and a phone number."
)


_ONE_QUESTION = "Next. Ask only about the first item below, one question, then wait:"

_UNKNOWN_FIELD = (
    "Internal: that field name is not valid; valid field names are "
    + ", ".join(FIELD_NAMES)
    + ". Call the tool again with one of them; do not mention this to the caller."
)


def _record_instruction(result: RecordResult) -> str:
    if result.escalated:
        # The flow has stopped collecting: lead with its hint (for injury or danger
        # it starts with the 112/108 advice) and never tell the model to re-ask.
        status = (f"Recorded {result.field}." if result.ok
                  else f"Could not record {result.field}.")
        return f"{result.hint} ({status} Stop collecting claim details.)"
    if result.ok:
        parts = [f"Recorded {result.field}" + (f" as {result.value}." if result.value is not None else ".")]
        if result.reason:
            parts.append(result.reason)
        parts.append(f"{_ONE_QUESTION} {result.hint}")
        return " ".join(parts)
    return (
        f"Not recorded: {result.field}. Tell the caller in one sentence: {result.reason} "
        f"Then ask again. {_ONE_QUESTION} {result.hint}"
    )


# ---- the agent ----------------------------------------------------------------


class DavidAgent(Agent):
    def __init__(self, flow: ClaimFlow, publish_state: Publisher | None = None) -> None:
        super().__init__(instructions=SYSTEM_PROMPT)
        self._flow = flow
        self._publish_state = publish_state or _noop_publish

    @property
    def flow(self) -> ClaimFlow:
        return self._flow

    async def publish(self, last_result: RecordResult | None = None) -> None:
        """Send the current state; a failing publisher never breaks the call."""
        try:
            out = self._publish_state(state_snapshot(self._flow, last_result))
            if inspect.isawaitable(out):
                await out
        except Exception as e:  # noqa: BLE001 - the panel is best effort
            logger.warning("claim state publish failed: %s", type(e).__name__)

    async def _record(self, method: Callable[[str, str], RecordResult], field: str, value: str) -> str:
        if field not in FIELD_NAMES:  # only reachable if schema validation is bypassed
            return _UNKNOWN_FIELD
        try:
            result = method(field, value)
        except Exception as e:  # noqa: BLE001 - never raise into the LLM
            logger.error("record failed: %s", type(e).__name__)
            return _GENERIC_FAILURE
        await self.publish(result)
        return _record_instruction(result)

    @function_tool
    async def record_field(self, field: FieldName, value: str) -> str:
        """Save one fact the caller just stated about their claim. Call it once per fact, right after the caller says it, even when several facts come in one sentence.

        The result says whether it was recorded (with the reason if not) and what to ask next.

        Args:
            field: Which claim detail this is.
            value: The caller's answer in their own words, for example "no one is hurt", "MH 12 AB 1234", "yesterday evening", "yes".
        """
        return await self._record(self._flow.record, field, value)

    @function_tool
    async def skip_field(self, field: OptionalFieldName) -> str:
        """Skip an OPTIONAL detail (driver name, driver licence, whether the driver is insured, FIR number) when the caller does not have it or prefers to give it later. The claim can still be logged.

        Args:
            field: The optional detail being skipped.
        """
        try:
            result = self._flow.skip(field)
        except Exception as e:  # noqa: BLE001 - never raise into the LLM
            logger.error("skip failed: %s", type(e).__name__)
            return _GENERIC_FAILURE
        await self.publish(result)
        return _record_instruction(result)

    @function_tool
    async def skip_optional_details(self) -> str:
        """Skip ALL optional details (driver details and FIR number) because the caller is in a hurry, says it is urgent, or asks to speed up. The claim is still logged, and the surveyor collects them later."""
        try:
            result = self._flow.skip_optional()
        except Exception as e:  # noqa: BLE001 - never raise into the LLM
            logger.error("skip failed: %s", type(e).__name__)
            return _GENERIC_FAILURE
        await self.publish(result)
        return _record_instruction(result)

    @function_tool
    async def correct_field(self, field: FieldName, value: str) -> str:
        """Replace a fact that was already recorded, when the caller changes or corrects it. After a correction, read back again before submitting.

        Args:
            field: The field being corrected (same names as record_field).
            value: The corrected answer in the caller's own words.
        """
        return await self._record(self._flow.correct, field, value)

    @function_tool
    async def report_danger(self, description: str) -> str:
        """Call at once if the caller or anyone else is in danger: fire, threats, an angry crowd, being stuck in an unsafe place. For injuries use record_field with field "injuries" instead. The result says what to tell the caller.

        Args:
            description: A few words on the danger, for example "car on fire".
        """
        try:
            hint = self._flow.report_danger(description)  # leads with the 112/108 advice
        except Exception as e:  # noqa: BLE001
            logger.error("report_danger failed: %s", type(e).__name__)
            hint = ("Tell the caller to call 112 for police or emergency and 108 for an "
                    "ambulance if anyone needs one. Then offer a callback.")
        await self.publish()
        return f"Emergency. {hint}"

    @function_tool
    async def request_callback(self, reason: CallbackReason, preferred_window: str, phone: str) -> str:
        """Book a callback from a human claims officer. Use it when the caller asks for a human, is angry or distressed, wants anything outside claim registration (quotes, new policy, billing, policy changes, claim status), or after an emergency. Ask for the preferred time window and phone number first.

        Args:
            reason: Pick the closest code: caller_request (asked for a human), distressed (angry or upset), out_of_scope (quotes, new policy, billing, policy changes, claim status), coverage_question (cover, payout, premium, approval), danger, injury, or other.
            preferred_window: When the caller wants to be called, for example "today after 5 pm".
            phone: The caller's 10 digit mobile number. Leave empty to use the number already recorded.
        """
        try:
            callback_id = self._flow.request_callback(reason, preferred_window, phone)
        except ValueError as e:
            return (
                f"Callback not booked: {e} Ask for a 10 digit mobile number, "
                "then call request_callback again."
            )
        except Exception as e:  # noqa: BLE001
            logger.error("request_callback failed: %s", type(e).__name__)
            return "Callback not booked because of a technical problem. Apologise and ask the caller to call back later."
        await self.publish()
        return f"Callback booked, reference {callback_id}. {self._flow.next_prompt_hint()}"

    @function_tool
    async def read_back_details(self) -> str:
        """Get every recorded claim detail to read back to the caller before submitting. Required before confirm_and_submit."""
        try:
            text = self._flow.read_back()
        except ValueError as e:
            return f"Cannot read back yet: {e} Next: {self._flow.next_prompt_hint()}"
        except Exception as e:  # noqa: BLE001
            logger.error("read_back failed: %s", type(e).__name__)
            return _GENERIC_FAILURE
        await self.publish()
        return (
            "Read this to the caller slowly, plates and numbers character by character, "
            f"then ask them to confirm everything is correct. {text}"
        )

    @function_tool
    async def confirm_and_submit(self) -> str:
        """Submit the claim. Only call this after read_back_details and after the caller has clearly confirmed that all the details are correct."""
        try:
            self._flow.confirm_and_submit()
        except ValueError as e:
            return f"Not submitted: {e} Next: {self._flow.next_prompt_hint()}"
        except Exception as e:  # noqa: BLE001
            logger.error("submit failed: %s", type(e).__name__)
            return _GENERIC_FAILURE
        await self.publish()
        return f"Claim submitted. {self._flow.next_prompt_hint()}"


# ---- session telemetry -------------------------------------------------------------


def _first_e2e_latency(items: Any) -> tuple[float | None, bool]:
    """(e2e latency of the first assistant message that reports one, any assistant message spoken)."""
    replies = [i for i in items if getattr(i, "type", None) == "message"
               and getattr(i, "role", None) == "assistant"]
    for msg in replies:
        value = (getattr(msg, "metrics", None) or {}).get("e2e_latency")
        if value is not None:
            return float(value), True
    return None, bool(replies)


def attach_session_telemetry(session: Any, flow: ClaimFlow, *, model: str | None, content: Any = None) -> None:
    """Subscribe to the livekit-agents 1.8.11 session events that feed telemetry.

    - "metrics_collected" (MetricsCollectedEvent.metrics: EOU/LLM/TTS/STT metrics)
      -> per-component turn_metrics and llm_usage. livekit 1.8.11 logs a
      deprecation warning on subscribe; the event is still emitted.
    - "speech_created" (SpeechCreatedEvent.speech_handle, .source) -> when the
      SpeechHandle is done, one turn_metrics kind "turn" summary. Its
      response_latency_ms is the first assistant ChatMessage.metrics["e2e_latency"]
      of the handle (user stopped speaking -> agent started speaking), else the
      component sum (see telemetry.py).
    - "user_input_transcribed" (transcript, is_final) -> danger_signal on final
      transcripts that mention injury or danger. The text is never stored or logged.
    - "conversation_item_added" (messages) and "function_tools_executed" (tool calls and results) -> rows via
      `content` (never events); the system prompt is recorded once at attach.
    - "close" (CloseEvent) -> call_ended (once; the worker's shutdown hook is a backstop).
    Handlers never raise into the session.
    """
    mapper = MetricsMapper(flow.call_id, flow.clock, model=model)

    def on_metrics(ev: Any) -> None:
        try:
            for event in mapper.map(ev.metrics, step=flow.current_step().name):
                safe_emit(flow.sink, event)
        except Exception as e:  # noqa: BLE001
            logger.warning("metrics telemetry failed: %s", type(e).__name__)

    def on_speech_created(ev: Any) -> None:
        try:
            handle, source = ev.speech_handle, ev.source

            def on_done(h: Any) -> None:
                try:
                    e2e, spoke = _first_e2e_latency(h.chat_items)
                    event = mapper.finish_speech(h.id, e2e_latency_s=e2e, interrupted=h.interrupted,
                                                 spoke=spoke, source=source,
                                                 step=flow.current_step().name)
                    if event is not None:
                        safe_emit(flow.sink, event)
                except Exception as e:  # noqa: BLE001
                    logger.warning("turn telemetry failed: %s", type(e).__name__)

            handle.add_done_callback(on_done)
        except Exception as e:  # noqa: BLE001
            logger.warning("speech telemetry failed: %s", type(e).__name__)

    def on_transcript(ev: Any) -> None:
        try:
            text = ev.transcript or ""
            if ev.is_final and mentions_danger(text):
                flow.emit_event(tm.DANGER_SIGNAL)
            if ev.is_final and wants_speed(text):   # enforced in code, not left to the model
                flow.skip_optional()
        except Exception as e:  # noqa: BLE001
            logger.warning("transcript telemetry failed: %s", type(e).__name__)

    def on_item(ev: Any) -> None:
        if content is None:
            return
        try:
            item = ev.item
            kind = getattr(item, "type", None)
            if kind == "message":
                text = item.text_content
                if text:
                    content.message(item.role, "message", text)
        except Exception as e:  # noqa: BLE001
            logger.warning("content telemetry failed: %s", type(e).__name__)

    def on_tools(ev: Any) -> None:
        # livekit 1.8.11 emits tool items only here (never on conversation_item_added); the two
        # lists are parallel (same index, same call_id).
        if content is None:
            return
        try:
            for call, out in zip(ev.function_calls, ev.function_call_outputs):
                content.message("assistant", "tool_call", call.name,
                                {"arguments": call.arguments, "call_id": call.call_id})
                content.message("tool", "tool_result", out.output,
                                {"name": out.name, "call_id": out.call_id, "is_error": out.is_error})
        except Exception as e:  # noqa: BLE001
            logger.warning("tool content telemetry failed: %s", type(e).__name__)

    def on_close(_ev: Any) -> None:
        try:
            flow.end_call()
        except Exception as e:  # noqa: BLE001
            logger.warning("call_ended telemetry failed: %s", type(e).__name__)

    session.on("metrics_collected", on_metrics)
    session.on("speech_created", on_speech_created)
    session.on("user_input_transcribed", on_transcript)
    session.on("conversation_item_added", on_item)
    session.on("function_tools_executed", on_tools)
    if content is not None:
        content.message("system", "system", SYSTEM_PROMPT)
    session.on("close", on_close)


# ---- session factory (the only place vendor plugins are chosen) ---------------

_BUILD = object()  # sentinel: construct the default component


def load_vad(min_silence_s: float = 0.3) -> Any:
    """Load the voice activity detector (called in the worker's prewarm).

    The detector's own silence timer (0.55 s by default) sets a floor under the endpointing wait, so
    it is lowered together with ENDPOINTING_MIN_DELAY; otherwise the shorter wait changes nothing."""
    return silero.VAD.load(min_silence_duration=min_silence_s)


def build_session(settings: Settings, *, vad: Any = _BUILD, turn_detector: Any = _BUILD) -> AgentSession:
    """Build the voice pipeline from settings.

    `vad` and `turn_detector` can be injected (prewarmed VAD in the worker; a stand-in
    in tests, since the English turn detector needs a running job context).
    """
    if settings.stt_provider not in SUPPORTED_STT:
        raise ValueError(
            f"Unknown STT provider '{settings.stt_provider}'. Supported: {', '.join(SUPPORTED_STT)}."
        )
    if settings.tts_provider not in SUPPORTED_TTS:
        raise ValueError(
            f"Unknown TTS provider '{settings.tts_provider}'. Supported: {', '.join(SUPPORTED_TTS)}."
        )

    stt = deepgram.STT(model=DEEPGRAM_MODEL, language=DEEPGRAM_LANGUAGE)
    if settings.tts_provider == "deepgram":
        tts = deepgram.TTS(model=settings.deepgram_tts_model)
    else:
        tts = cartesia.TTS(voice=CARTESIA_VOICE_ID, language="en")
    llm = anthropic.LLM(model=settings.llm_model, caching="ephemeral")
    if vad is _BUILD:
        vad = load_vad()
    if turn_detector is _BUILD:
        turn_detector = EnglishModel()

    return AgentSession(
        stt=stt,
        tts=tts,
        llm=llm,
        vad=vad,
        turn_handling={
            "turn_detection": turn_detector,
            "endpointing": {"min_delay": settings.endpointing_min_delay},   # shorter wait = quicker replies
        },
    )
