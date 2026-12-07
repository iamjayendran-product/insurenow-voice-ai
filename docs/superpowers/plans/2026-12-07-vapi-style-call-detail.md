# Vapi-style call detail Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Rebuild the dashboard Calls view like Vapi's call-detail screen, with stored transcripts, messages and claim values (no audio).

**Architecture:** The worker records conversation items and recorded claim values into two new SQLite tables via a small `ContentRecorder`. A new `/metrics/calls/{id}/content` endpoint serves them; existing endpoints stay content-free and gain cost, latency and list fields. The Calls page gets a tabbed detail panel built with the existing `el()` helpers and glass tokens.

**Tech Stack:** Python 3.12, FastAPI, SQLite, livekit-agents 1.8.11, vanilla ES modules, pytest, node `.test.mjs` for JS logic.

**Spec:** `docs/superpowers/specs/2026-12-07-vapi-style-call-detail-design.md`

## Global Constraints

- No audio is stored, recorded or played. No Recording section.
- Content (transcripts, messages, field values) lives only in `call_messages` / `call_fields` and `/metrics/calls/{id}/content`. It never enters `events`, logs, `/metrics/summary|funnel|latency|calls` or `/metrics/calls/{id}`.
- `RECORD_CALLS` env flag, default on (`"0"`, `"false"`, `"no"`, `"off"` disable). When off nothing is written and the tabs say "Not recorded for this call".
- Handlers never raise into the session (log `type(e).__name__` only, never content).
- JS: `createElement` / `textContent` only, no HTML strings. Reuse `el`, `fmt*` from `dashboard-render.js`.
- Tab order: Transcripts, Logs, Analysis, Structured Outputs, Messages, Call Cost, Latency Summary.
- Transport latency is "not measured". Cost uses `COST_*` rates; unset rates show "rate not set", never a guessed price.
- Analysis is rule-based (no LLM summary). Success = a claim reference exists.
- The greeting must disclose that the conversation text is saved (it currently says only that no audio is stored).

## Review Focus

- Caller text containing HTML or `<script>`: must render as text.
- A call with zero messages or `RECORD_CALLS` off: tabs show an empty state, no crash.
- A transcript with a phone number or policy number: appears only in `/content`, never in `/metrics/calls/{id}`, `events`, or logs.
- Unknown call id on `/content`: 404 like the other call routes.
- Call still in progress: tabs render partial data and refresh without losing the selected tab.
- Cost with unset rates: no `NaN` or `$0.00` implying free; shows "rate not set".

---

### Task 1: Setting and store tables

**Files:**
- Modify: `src/insurenow/config.py`, `src/insurenow/store.py`
- Test: `tests/test_config.py`, `tests/test_store.py`

**Interfaces:**
- Produces: `Settings.record_calls: bool` (default `True`, from `RECORD_CALLS`);
  `SqliteClaimStore.add_message(call_id: str, ts: str, role: str, kind: str, text: str, data: dict | None = None) -> None`;
  `add_field_value(call_id: str, ts: str, field: str, value: str) -> None`;
  `list_messages(call_id: str) -> list[dict]` (keys `id, call_id, ts, role, kind, text, data`, ordered by id);
  `list_field_values(call_id: str) -> list[dict]` (keys `call_id, ts, field, value`, ordered by id, latest value per field is last).
- `kind` is one of `"message"`, `"tool_call"`, `"tool_result"`, `"system"`.

- [ ] **Step 1: Failing tests.** `test_record_calls_flag`: default True; `RECORD_CALLS=0|false|no|off` gives False. `test_messages_roundtrip`: add two messages, `list_messages` returns them in order with `data` as a dict. `test_field_values_roundtrip` and `test_content_tables_isolated_from_events`: `list_events` is unchanged after adds.
- [ ] **Step 2: Run** `uv run pytest tests/test_config.py tests/test_store.py -q`. Expected: FAIL.
- [ ] **Step 3: Implement** the setting and `CREATE TABLE IF NOT EXISTS call_messages(id INTEGER PRIMARY KEY AUTOINCREMENT, call_id TEXT NOT NULL, ts TEXT NOT NULL, role TEXT NOT NULL, kind TEXT NOT NULL, text TEXT NOT NULL, data TEXT NOT NULL)` and `call_fields(id INTEGER PRIMARY KEY AUTOINCREMENT, call_id, ts, field, value)` plus an index on `call_id`, next to the `events` table in `store.py`. Serialize `data` as JSON.
- [ ] **Step 4: Run** the same command. Expected: PASS.
- [ ] **Step 5: Commit** `feat: record_calls setting and content tables`.

### Task 2: Capture in the worker

**Files:**
- Create: `src/insurenow/content.py`
- Modify: `src/insurenow/agent.py` (`attach_session_telemetry`, `GREETING`), `src/insurenow/flow.py` (`ClaimFlow.__init__`, `record`, `correct`), `src/insurenow/worker.py`
- Test: `tests/test_content.py`, `tests/test_agent.py`, `tests/test_flow.py`

**Interfaces:**
- Consumes: Task 1 store methods.
- Produces: `ContentRecorder(store, call_id: str, *, enabled: bool)` with `message(role, kind, text, data=None)`, `field(field, value)`, `close(timeout: float = 5.0)`. Writes on one background worker thread; every method is a no-op when `enabled` is False and never raises. `ClaimFlow(..., content: ContentRecorder | None = None)`; `attach_session_telemetry(session, flow, *, model, content=None)`.

- [ ] **Step 1: Failing tests.** `test_disabled_recorder_writes_nothing`; `test_recorder_writes_in_order_and_close_drains`; `test_recorder_never_raises_on_store_error`; `test_flow_record_emits_field_value` (successful `record` and `correct` call `content.field(field, raw_text)`, a failed record does not); `test_conversation_item_handler_records_user_and_assistant_messages` (fake session with `.on`; fire a `conversation_item_added`-shaped event with `item.role`, `item.text_content`; assert one message each); `test_greeting_discloses_transcript_saved` (`"conversation" in GREETING.lower()` and `"saved"` or `"stored"` present, and still says no audio recording).
- [ ] **Step 2: Run** `uv run pytest tests/test_content.py tests/test_agent.py tests/test_flow.py -q`. Expected: FAIL.
- [ ] **Step 3: Implement.** In `attach_session_telemetry` subscribe `session.on("conversation_item_added", ...)`: for `ChatMessage` items record `role` (`user`/`assistant`/`system`) and `item.text_content`; for tool calls and results (items whose `type` is `function_call` / `function_call_output`) record `kind` `tool_call`/`tool_result` with name and arguments in `data`. Skip `AgentHandoff`. Guard with try/except per existing pattern. In `ClaimFlow.record` / `correct`, call `content.field(field, text)` right after the `FIELD_RECORDED` emit. In `worker.py` build the recorder from `settings.record_calls`, pass to flow and session, and call `content.close()` in `_shutdown` before `store.close()`. New `GREETING` sentence: "This call is processed only to register your claim; the conversation text is saved with your claim, and no audio recording is stored."
- [ ] **Step 4: Run** the same command plus `uv run pytest -q -x`. Expected: PASS (real-LLM tests skip without a key).
- [ ] **Step 5: Commit** `feat: capture transcripts and claim values, disclose in greeting`.

### Task 3: Content endpoint and list fields

**Files:**
- Modify: `src/insurenow/api.py`, `src/insurenow/dashboard.py`
- Test: `tests/test_dashboard_api.py`

**Interfaces:**
- Consumes: Task 1 store methods; `dash.parse_call_id`.
- Produces: `GET /metrics/calls/{id}/content` returns `{"call_id", "recorded": bool, "messages": [{"index", "t_offset_s", "role", "kind", "text", "data"}], "fields": [{"field", "value", "t_offset_s"}]}`; 404 `{"detail": "Unknown call"}` if the call has no events; 422 on a bad id; `recorded` is False when there are no messages. `GET /metrics/calls` rows gain `ended_reason: str` (one of `completed`, `escalated`, `abandoned`, `in_progress`, derived from `outcome`), `type: "Web"`, `prompt_version: str | None` (first 12 chars of the prompt hash if the call_started data has one, else None). `/metrics/calls?call_id=<prefix>` filters by call id substring.

- [ ] **Step 1: Failing tests.** `test_content_returns_messages_and_fields`; `test_content_unknown_call_404`; `test_content_bad_id_422`; `test_content_not_recorded_flag`; `test_content_not_in_other_endpoints` (seed a message containing `9876543210`, GET `/metrics/summary`, `/metrics/calls`, `/metrics/calls/{id}`, `/metrics/calls/{id}/events`; the number appears in none); `test_calls_list_has_ended_reason_type_and_filter`.
- [ ] **Step 2: Run** `uv run pytest tests/test_dashboard_api.py -q`. Expected: FAIL.
- [ ] **Step 3: Implement** `content_payload(call_id, events, messages, fields)` in `dashboard.py` (offsets from the call's first event, text capped at 4000 chars, `data` passed through as JSON-safe) and wire the route in `api.py` after the events route. Extend the list row builder.
- [ ] **Step 4: Run** the same command. Expected: PASS.
- [ ] **Step 5: Commit** `feat: call content endpoint and list fields`.

### Task 4: Cost, latency summary and assistant payloads

**Files:**
- Modify: `src/insurenow/metrics.py` (`call_detail`), `src/insurenow/dashboard.py` (`call_detail_payload`), `src/insurenow/api.py`
- Test: `tests/test_metrics.py`, `tests/test_dashboard_api.py`

**Interfaces:**
- Produces on `/metrics/calls/{id}`: `cost_breakdown: {"total_usd": float|None, "complete": bool, "items": [{"key": "stt"|"llm"|"tts"|"platform", "label", "usd": float|None, "pct": float|None, "detail": {...}}]}` where `detail` has `audio_s` (stt), `prompt_tokens`, `cached_tokens`, `completion_tokens` (llm), `characters` (tts), `minutes` (platform). `usd` is None when that rate is unset. `latency_summary: {"turns": int, "avg_turn_ms": float|None, "components": [{"key": "transcriber"|"endpointing"|"llm"|"voice"|"transport", "label", "avg_ms": float|None}]}`; `transport.avg_ms` is always None. `GET /metrics/assistant` returns `{"name": "David", "per_minute_cost_usd": float|None, "avg_latency_ms": float|None, "transcriber": {"label", "provider", "model"}, "model": {...}, "voice": {...}}` from settings and recent events (24h).

- [ ] **Step 1: Failing tests.** `test_cost_breakdown_unset_rates_gives_none_not_zero`; `test_cost_breakdown_sums_and_percentages` (all rates set; items sum to total, pct sums to about 100); `test_latency_summary_components_and_transport_none`; `test_assistant_endpoint_shape`.
- [ ] **Step 2: Run** `uv run pytest tests/test_metrics.py tests/test_dashboard_api.py -q`. Expected: FAIL.
- [ ] **Step 3: Implement** by reusing the stats already in `call_detail` (`prompt_tokens`, `tts_chars`, `stt_audio_s`, turn component timings). Platform cost uses `livekit_per_agent_minute`. Percentages only when `total_usd` is not None and above 0.
- [ ] **Step 4: Run** the same command. Expected: PASS.
- [ ] **Step 5: Commit** `feat: cost breakdown, latency summary and assistant payloads`.

### Task 5: Tabbed detail panel (Transcripts, Logs, Analysis, Structured Outputs, Messages)

**Files:**
- Create: `web/call-tabs.js`
- Modify: `web/call-detail.js`, `web/calls-logic.js`, `web/dashboard.js` (detail source also fetches content), `web/dashboard-mock.js`, `web/dashboard.css`
- Test: `tests/calls_logic.test.mjs`, `tests/test_web_static.py`

**Interfaces:**
- Consumes: Task 3 `/content`.
- Produces: `TABS` in `calls-logic.js` (ordered array of `{key, label}` in the Global Constraints order); `renderCallDetail(root, d, content, {tab, onTab})` where `tab` is the selected key; `call-tabs.js` exports `renderTabBar`, `transcriptTab`, `messagesTab`, `structuredTab`, `analysisTab`, `logsTab` (wraps the existing event log). The detail panel header becomes Vapi's: title with date, call ID, assistant "David", ended reason, cost, duration.

- [ ] **Step 1: Failing tests.** In `calls_logic.test.mjs`: `TABS` order and keys; `parseRoute("#/calls/<id>/messages")` returns `tab: "messages"` (unknown tab falls back to `transcripts`). In `test_web_static.py`: `call-tabs.js` exists, contains no `innerHTML`, and `dashboard.html` is unchanged except what Task 7 adds.
- [ ] **Step 2: Run** `node --test tests/calls_logic.test.mjs` and `uv run pytest tests/test_web_static.py -q`. Expected: FAIL.
- [ ] **Step 3: Implement.** Selected tab lives in the URL hash so a 10 s refresh keeps it. Transcripts: user/assistant bubbles with `fmtOffset` timestamps, glass tokens. Messages: all items including tool calls (name and arguments) in a `<pre>`-free monospace block using `textContent`. Structured Outputs: field, caller's value, status, using the latest value per field. Analysis: outcome, success (claim reference present), steps reached, flags, escalation reason. Empty states: "Not recorded for this call". Update the mock bundle with a few messages, including one with `<b>x</b>` text.
- [ ] **Step 4: Run** both commands plus `uv run pytest -q`. Expected: PASS. Then open `/dashboard.html?mock=1#/calls` and confirm every tab renders and the `<b>` shows literally.
- [ ] **Step 5: Commit** `feat: tabbed call detail with transcripts, messages and structured outputs`.

### Task 6: Call Cost and Latency Summary tabs

**Files:**
- Create: `web/call-cost.js`
- Modify: `web/call-tabs.js`, `web/dashboard-mock.js`, `web/call.css` or `web/dashboard.css`
- Test: `tests/calls_logic.test.mjs`

**Interfaces:**
- Consumes: Task 4 `cost_breakdown`, `latency_summary`.
- Produces: `donutSegments(items) -> [{key, pct, start, end}]` in `calls-logic.js` (pure, for tests); `costTab(d)` and `latencyTab(d)`.

- [ ] **Step 1: Failing tests.** `donutSegments` returns cumulative start/end summing to 1 and returns `[]` when all `usd` are None. Only the pure helper is unit-tested; the tabs are checked in mock mode.
- [ ] **Step 2: Run** `node --test tests/calls_logic.test.mjs`. Expected: FAIL.
- [ ] **Step 3: Implement.** Call Cost: Total Cost, Duration, Categories tiles; Currency / Quantity toggle; SVG donut built with `createElementNS`; legend rows with percentages; per-category cards (STT audio seconds, LLM prompt/cached/completion tokens, TTS characters, platform minutes). Unset rate shows "rate not set". Latency Summary: Turns, Avg Turn tiles; one stacked breakdown bar; six component cards (transport shows "not measured"). Keep the existing per-turn chart below.
- [ ] **Step 4: Run** the node tests and `uv run pytest -q`; check both tabs in mock mode and against the live API with a real call id.
- [ ] **Step 5: Commit** `feat: call cost and latency summary tabs`.

### Task 7: Logs list, Assistant strip, docs

**Files:**
- Modify: `web/dashboard.html`, `web/dashboard.js`, `web/call-detail.js` (`renderCallsList`), `web/calls-logic.js`, `web/dashboard.css`, `README.md`
- Test: `tests/calls_logic.test.mjs`, `tests/test_web_static.py`

**Interfaces:**
- Consumes: Task 3 list fields, Task 4 `/metrics/assistant`.
- Produces: `filterCalls(rows, {outcome, query, type})` gains `type` (`"all"` or `"Web"`); the list renders as a table with columns Call ID, Version, Type, Ended Reason, Started, Duration; filters: Time Range (existing range select), Call ID search, Call Types select.

- [ ] **Step 1: Failing tests.** `filterCalls` by type and by call-id substring; the table row link still points at `#/calls/<id>`.
- [ ] **Step 2: Run** `node --test tests/calls_logic.test.mjs`. Expected: FAIL.
- [ ] **Step 3: Implement** the table, the Assistant strip above the list (Cost, Latency, and Transcriber / Model / Voice cards from `/metrics/assistant`), and a README section: content is stored, `RECORD_CALLS`, no auth on the local API, and the `--env-file .env` uvicorn command.
- [ ] **Step 4: Run** `uv run pytest -q` and `node --test tests/*.test.mjs`. Restart the API with `--env-file .env`, open the Calls view with a real call, and confirm list, strip and all seven tabs. Place one live call and confirm its transcript appears.
- [ ] **Step 5: Commit** `feat: calls table, assistant strip, docs`.
