"""LiveKit worker for David. Run: `uv run python -m insurenow.worker dev` (or start, console).

Before the first run, fetch the turn detector weights once:
`uv run python -m insurenow.worker download-files`.
"""

from __future__ import annotations

import asyncio
import json
import logging

from dotenv import load_dotenv

from insurenow.logging_setup import install_pii_log_filter

load_dotenv()
# Before the CLI sets up logging: framework DEBUG logs carry `lk.pii.*` extras
# (tool arguments, transcripts) that must never be printed.
install_pii_log_filter()

from livekit.agents import AgentServer, JobContext, JobProcess, cli  # noqa: E402

from insurenow.agent import (  # noqa: E402
    GREETING,
    STATE_TOPIC,
    DavidAgent,
    attach_session_telemetry,
    build_session,
    load_vad,
)
from insurenow.clock import local_today  # noqa: E402
from insurenow.config import load_settings  # noqa: E402
from insurenow.content import ContentRecorder  # noqa: E402
from insurenow.flow import ClaimFlow  # noqa: E402
from insurenow.store import SqliteClaimStore, seed_policies  # noqa: E402
from insurenow.telemetry import CompositeSink, JsonLogSink, SqliteEventSink, new_call_id  # noqa: E402

logger = logging.getLogger("insurenow.worker")


def prewarm(proc: JobProcess) -> None:
    """Load the VAD once per process, before jobs arrive."""
    install_pii_log_filter()  # also runs here: job processes are spawned fresh
    proc.userdata["vad"] = load_vad(load_settings().vad_min_silence)


server = AgentServer(setup_fnc=prewarm)


def make_publisher(ctx: JobContext):
    async def publish(payload: dict) -> None:
        await ctx.room.local_participant.publish_data(
            json.dumps(payload), topic=STATE_TOPIC, reliable=True
        )

    return publish


CAP_GOODBYE = ("I'm sorry, we've reached the time limit for this call. "
               "Please call back or use the claim page if we haven't finished. Goodbye.")


async def _cancel(task: asyncio.Task) -> None:
    task.cancel()


# No agent_name: automatic dispatch, so the dev worker joins every room.
@server.rtc_session()
async def entrypoint(ctx: JobContext) -> None:
    settings = load_settings()
    await ctx.connect()

    store = SqliteClaimStore(settings.db_path)
    seed_policies(store, demo_only=True)

    # One call_id for the flow and every event of this call.
    # SqliteEventSink writes from its own thread, so a locked DB never stalls audio.
    event_writer = SqliteEventSink(store)
    sink = CompositeSink(event_writer, JsonLogSink())
    call_id = new_call_id()
    content = ContentRecorder(store, call_id, enabled=settings.record_calls)
    flow = ClaimFlow(store, local_today(settings.timezone), sink=sink, call_id=call_id, content=content,
                     lenient=not settings.strict_policy_check)

    # One callback: shutdown callbacks run concurrently, and call_ended must be
    # written before the store closes. end_call is idempotent (session "close"
    # usually emits it first); the writer drains in a thread, off the event loop.
    async def _shutdown() -> None:
        flow.end_call()
        await asyncio.to_thread(event_writer.close, 5.0)
        await asyncio.to_thread(content.close, 5.0)
        store.close()

    ctx.add_shutdown_callback(_shutdown)
    agent = DavidAgent(flow, publish_state=make_publisher(ctx))

    vad = ctx.proc.userdata.get("vad")
    session = build_session(settings, **({"vad": vad} if vad is not None else {}))
    attach_session_telemetry(session, flow, model=settings.llm_model, content=content)
    flow.start_call(model=settings.llm_model)
    await session.start(agent=agent, room=ctx.room)

    # Interruptible on purpose: a caller who says "my friend is hurt" over the
    # greeting must be heard, even if that cuts the greeting short.
    greeting = session.say(GREETING, allow_interruptions=True)
    await greeting.wait_for_playout()
    flow.mark_consent_given()  # the processing / no-recording notice has been played
    await agent.publish()

    if settings.max_call_seconds > 0:
        async def _cap() -> None:
            await asyncio.sleep(settings.max_call_seconds)
            logging.getLogger(__name__).info("call hit the %ss cap, ending it", settings.max_call_seconds)
            try:
                await session.say(CAP_GOODBYE, allow_interruptions=False).wait_for_playout()
            finally:
                ctx.shutdown(reason="max call duration")
        cap_task = asyncio.create_task(_cap())
        ctx.add_shutdown_callback(lambda: _cancel(cap_task))


if __name__ == "__main__":
    cli.run_app(server)
