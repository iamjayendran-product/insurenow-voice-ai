# Vapi-style call detail (transcripts, no audio) - design

Date: 2026-12-07. Status: awaiting approval.

## Intent and why

The Calls view should look and work like Vapi's call-detail screen: a Logs list of calls, and
a detail panel with Transcripts, Logs, Analysis, Structured Outputs, Messages, Call Cost and
Latency Summary tabs, plus an Assistant strip (cost/min, latency, transcriber/model/voice
cards). The owner wants every metric Vapi captures, laid out the same way, in the current
monochrome glass UI.

The owner chose to **store and show real call content** (reversing the earlier "never store
transcripts or values" rule) but **not audio** (approach C).

## Goals

- Same layout and tab order as the screenshots, restyled with glass.css / dashboard.css tokens.
- Transcripts, Messages and Structured Outputs show real content.
- Call Cost shows per-component breakdown (STT, LLM, TTS, platform) with a Currency / Quantity toggle and donut.
- Latency Summary shows turns, avg turn, a breakdown bar and per-component averages.
- Logs list with Time Range, Call ID and Call Types filters.

## Non-goals

- Audio recording, waveform and player (the Recording section is omitted, not stubbed).
- Auth for the API, retention jobs, redaction. The demo stays local and unauthenticated.
- LLM-generated call summaries.
- Transport latency (not measured by the worker; shown as "not measured").

## Anti-goals

- Real content leaking into logs, telemetry events or the existing metrics endpoints.
  Content lives only in its own tables and its own endpoint.
- Breaking the existing dashboard, evals or the "events only" KPI rule.

## Constraints

- livekit-agents 1.8.11, SQLite behind `SqliteClaimStore`, vanilla JS (createElement only, no HTML strings), existing `el()` helpers.
- Handlers must never raise into the session (existing pattern in `attach_session_telemetry`).
- Cost rates (`COST_*` env) are mostly unset today, so cost can be partial.

## Approaches considered

- **A.** Capture in the worker, store locally, plus WAV audio. Rejected: audio stream handling is the riskiest part and the owner did not ask for it once offered a choice.
- **B.** LiveKit Egress for audio. Rejected: needs a storage bucket, signed URLs, cost.
- **C (chosen).** Capture transcripts and conversation items in the worker, store in SQLite, no audio.

## Design

**Capture (worker).** In `attach_session_telemetry`, also subscribe to the session's
conversation-item event (verify the name in 1.8.11, likely `conversation_item_added`) and
write each user and assistant message, and each tool call with its arguments, to a new
`call_messages` table: `(id, call_id, ts, role, kind, text, data_json)`. Claim field values
recorded by the flow are written to `call_fields (call_id, field, value, ts)`. Guarded by
`RECORD_CALLS` (default on); when off, nothing is written and the tabs show "not recorded".

**API.** New `GET /metrics/calls/{id}/content` returns messages and fields. The existing
`/metrics/calls/{id}` stays content-free and gains `cost_breakdown` and `latency_summary`.
`GET /metrics/calls` gains `ended_reason`, `type` ("Web"), `prompt_version`, and accepts a
`call_id` filter. `GET /metrics/assistant` returns the Assistant strip data from settings.

**UI.** `call-detail.js` becomes a header (call ID, assistant, ended reason, cost,
duration) plus a tab bar. Tabs: Transcripts (chat bubbles with timestamps), Logs (existing
event log), Analysis (outcome, steps, flags, success = claim submitted), Structured Outputs
(field, value, status), Messages (all items including tool calls and the system prompt),
Call Cost, Latency Summary. The Calls list becomes a table with Vapi's filters. A call-page
note says the conversation is saved when `RECORD_CALLS` is on.

## Left to the builder

Exact conversation-event wiring, table migrations, tab keyboard handling, donut drawing (SVG),
test coverage for the new endpoints and capture handlers, README privacy section update.

## My calls (not yet agreed)

- `RECORD_CALLS` flag, default on.
- Deterministic Analysis, no LLM summary.
- Content in separate tables and endpoint, never in `events`.
- Assistant strip shows config and measured averages, not Vapi presets.
