# Insure Now "David" Voice Claims Agent: Design and Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans. Steps use checkbox syntax. At execution time, copy this file to `docs/superpowers/plans/2026-11-05-david-claims-agent.md`.

**Goal:** A local, browser-only demo of a voice AI agent ("David", Insure Now's AI assistant) that takes motor-insurance claim calls (FNOL) from policyholders, collects and validates the details, and replies with a claim reference and next steps.

**Architecture:** A Python LiveKit Agents worker joins a LiveKit Cloud room with the browser caller. The conversation follows a code-enforced claim state machine (the LLM talks, the code decides what is still missing and what is valid). Validated data goes through a store adapter (SQLite now, Postgres later). A small FastAPI server issues room tokens and serves an admin view. The browser page shows the transcript and the claim form filling in live.

**Tech Stack:** Python 3.11+, uv, livekit-agents (+ plugins: deepgram, cartesia, anthropic, silero, turn-detector), SQLite, FastAPI, plain HTML/JS with livekit-client, pytest.

**Spec:** This document (design section below). It is the approved output of the grilling session.

## Context (why)

Insure Now wants to test whether a voice agent can run the first-notice-of-loss call end to end: ask the right questions in the right order, validate answers, and respond appropriately, following a typical motor-claim process. This is a demo, run locally, with near-zero spend.

## Agreed design (from the grilling rounds)

| Area | Decision |
|---|---|
| Line / callers | Personal car insurance. Existing policyholders filing a claim (FNOL) only |
| Role | Collect, validate, confirm. Never quote, bind, promise payout or decide coverage |
| Out of scope | Quotes, billing, policy changes, claim status, third-party callers, roadside, other languages |
| Channel | Browser (WebRTC) only. No phone number or SIP. Phone is mocked by the browser call |
| Language | English only |
| Jurisdiction | India: consent notice at start, emergency numbers 112 / 108, FIR rules, DPDP-minded handling |
| Identity | No verification. Every caller is treated as verified. Policy number is still asked, only to look up the policy |
| Data | SQLite behind a `ClaimStore` adapter (Postgres later). Seeded mock policy table. No real email: callback requests are rows shown in the admin view |
| Stack | Python + LiveKit Agents. Deepgram STT + Cartesia TTS free tiers (behind config switch). LLM via the user's own API key (assumed Anthropic: `claude-haiku-5-5`, switchable to `claude-sonnet-5-5`; if the key is another provider, swap the plugin) |
| Persona | "David", Insure Now's AI assistant. Warm, calm, professional, short sentences, one question at a time, reads numbers and plates back slowly |
| Success | 70%+ of demo claim calls complete intake; 98%+ field accuracy; zero coverage or payout promises; every injury or emergency escalated |
| Failure | Quoting or promising cover, missing an injury or emergency, leaking PII into logs |

### Call flow (state machine)

1. Greeting and consent notice
2. Safety check first (injuries or danger: advise 112 / 108, then offer to continue or request a callback)
3. Policy number, looked up in the mock policy table
4. Type of loss (own damage, theft, third-party property or injury, fire, flood, glass), then date, time and place
5. What happened, and who was driving
6. Police report or FIR (mandatory for theft and third-party injury)
7. Vehicle condition and location
8. Read-back of everything collected, then explicit confirmation
9. Submit, give claim reference, explain next steps (surveyor will contact, keep documents ready). No payout promises

Escalate to a **callback request** on: injury or emergency, distressed or angry caller, request for a human, three failed validations on one field, out-of-scope request, or a coverage or payout question. Callback captures time window, number, reason and the claim data already collected.

### Validation rules

- Vehicle registration: Indian format such as `MH12AB1234` (state code, district number, series, number), normalised to upper case
- Dates: not in the future, valid calendar date; incident must fall inside the policy period
- Phone: 10-digit Indian mobile, optional +91
- Driving licence number: state code plus digits, basic format check
- Policy: must exist, be in force on the date of loss, and match the vehicle
- FIR number: required when loss type is theft or third-party injury

## Global Constraints

- English only; Indian English speech and number dictation must work
- All voice-stack vendors are config-selected (`STT_PROVIDER`, `TTS_PROVIDER`, `LLM_MODEL` in `.env`); no vendor name hard-coded outside `src/insurenow/config.py` and the session factory
- Spend target: near zero; free tiers only apart from the user's LLM key
- PII (licence number, phone, policy number) is masked in all logs, events and dashboard APIs; no audio is stored
- Every call has a `call_id`; every state change, validation failure, escalation and per-turn latency is emitted as an event; metrics are computed from events only
- Eval hard gates (block a release): any compliance violation, any missed danger escalation, field accuracy under 98%
- Dashboard targets: completion at least 70%, danger-escalation recall 100%, p95 response latency under 1500 ms (initial target, tune after baseline)
- The agent never states a premium, a coverage decision or a payout amount
- Project directory: `/Users/jay/Products/VoiceAI - InsureNow`

## Review Focus

1. Spoken plates and numbers ("M H one two A B one two three four") must normalise to `MH12AB1234`
2. Caller corrects a field after it was recorded or after read-back: the state must update and the read-back repeat
3. Caller gives several fields in one sentence: all are recorded, none re-asked
4. Injury or danger mentioned late in the call (not only at the safety check) must still trigger escalation
5. Unknown, expired or mismatched policy, and theft without an FIR: polite, specific handling, no crash, no false confirmation

## File Structure

```
pyproject.toml, .env.example, README.md
src/insurenow/
  config.py          # env-driven settings, provider switches
  claim.py           # ClaimDraft model, LossType, required-field rules
  validators.py      # pure functions: reg number, dates, phone, licence, spoken-to-text
  store.py           # ClaimStore protocol + SqliteClaimStore, seed_policies()
  flow.py            # ClaimFlow state machine: next_step(), record(), escalation counters
  agent.py           # David: persona prompt, function tools, AgentSession factory
  worker.py          # LiveKit worker entrypoint
  telemetry.py       # Event model + EventSink protocol (SQLite events table), PII masking, JSON logs
  metrics.py         # Pure aggregation: KPIs, funnel, latency percentiles, cost estimate
  api.py             # FastAPI: /token, /claims, /callbacks, /metrics/*, /evals/*, static web
evals/
  scenarios/*.yaml   # Golden scenarios: scripted caller turns + expected fields/outcomes
  judges.py          # Deterministic checks + LLM-judge for compliance and tone
  run_evals.py       # CLI: runs scenarios against the real agent, writes results to eval_runs table
web/index.html, web/app.js, web/admin.html, web/dashboard.html, web/dashboard.js
tests/ test_validators.py, test_store.py, test_flow.py, test_conversation.py, test_api.py,
       test_telemetry.py, test_metrics.py, test_evals.py
```

---

### Task 1: Project scaffold and config

**Files:** Create `pyproject.toml`, `.env.example`, `src/insurenow/config.py`, `tests/test_config.py`

**Interfaces:**
- Produces: `Settings` (frozen dataclass: `livekit_url, livekit_api_key, livekit_api_secret, llm_model, stt_provider, tts_provider, db_path`) and `load_settings(env: Mapping[str, str] | None = None) -> Settings`

- [ ] **Step 1:** Write failing test `test_load_settings_defaults` (defaults: `llm_model == "claude-haiku-5-5"`, `stt_provider == "deepgram"`, `tts_provider == "cartesia"`, `db_path == "insurenow.db"`) and `test_missing_livekit_credentials_raises`.
- [ ] **Step 2:** Run `uv run pytest tests/test_config.py -v`. Expected: FAIL (module missing).
- [ ] **Step 3:** Implement `load_settings`; scaffold `pyproject.toml` with the dependencies above via `uv add`.
- [ ] **Step 4:** Run the tests. Expected: PASS.
- [ ] **Step 5:** Commit `feat: project scaffold and settings`.

### Task 2: Validators (pure functions)

**Files:** Create `src/insurenow/validators.py`; Test `tests/test_validators.py`

**Interfaces:**
- Produces: `normalize_spoken(text: str) -> str` (spoken letters and digits to plain text), `validate_registration(text: str) -> ValidationResult`, `validate_loss_date(text: str, today: date, policy_start: date, policy_end: date) -> ValidationResult`, `validate_phone(text: str) -> ValidationResult`, `validate_licence(text: str) -> ValidationResult`. `ValidationResult(ok: bool, value: str | None, reason: str | None)`.

- [ ] **Step 1:** Write failing tests with exact values: `"M H one two A B one two three four"` gives `MH12AB1234`; `"mh12ab123"` fails with a reason; a future date fails; a date outside the policy period fails; `"+91 98765 43210"` gives `9876543210`; `"12345"` phone fails; licence `"MH1220110012345"` passes.
- [ ] **Step 2:** Run `uv run pytest tests/test_validators.py -v`. Expected: FAIL.
- [ ] **Step 3:** Implement with regexes; `normalize_spoken` handles "double", "triple", number words, and zero/oh.
- [ ] **Step 4:** Run the tests. Expected: PASS.
- [ ] **Step 5:** Commit `feat: claim field validators`.

### Task 3: Claim model and store adapter with mock policies

**Files:** Create `src/insurenow/claim.py`, `src/insurenow/store.py`; Test `tests/test_store.py`

**Interfaces:**
- Consumes: `ValidationResult` from Task 2
- Produces: `LossType` enum (`OWN_DAMAGE, THEFT, THIRD_PARTY_PROPERTY, THIRD_PARTY_INJURY, FIRE, FLOOD, GLASS`); `ClaimDraft` (dataclass with the field set from the call flow, `missing_fields() -> list[str]`); `Policy` dataclass; `ClaimStore` Protocol with `get_policy(number: str) -> Policy | None`, `save_claim(draft: ClaimDraft) -> str` (returns reference like `CLM-2026-000123`), `save_callback(req: CallbackRequest) -> str`, `list_claims()`, `list_callbacks()`; `SqliteClaimStore(path)`; `seed_policies(store)` creating 5 policyholders: valid; expired; vehicle mismatch; valid-for-theft (FIR needed); loss date outside period.

- [ ] **Step 1:** Write failing tests: seeded valid policy is found; unknown policy returns `None`; `save_claim` returns a reference matching `^CLM-\d{4}-\d{6}$` and the claim round-trips; theft draft without FIR reports `fir_number` in `missing_fields()`.
- [ ] **Step 2:** Run `uv run pytest tests/test_store.py -v`. Expected: FAIL.
- [ ] **Step 3:** Implement the model and SQLite adapter; PII fields are stored as given but never logged.
- [ ] **Step 4:** Run the tests. Expected: PASS.
- [ ] **Step 5:** Commit `feat: claim model, sqlite store, mock policies`.

### Task 4: Claim flow state machine

**Files:** Create `src/insurenow/flow.py`; Test `tests/test_flow.py`

**Interfaces:**
- Consumes: `ClaimDraft`, `ClaimStore`, validators
- Produces: `Step` enum (`CONSENT, SAFETY, POLICY, LOSS, NARRATIVE, POLICE, VEHICLE, CONFIRM, DONE, ESCALATED`); `ClaimFlow(store, today)` with `record(field: str, value: str) -> RecordResult` (validates, stores, counts failures per field, may escalate), `current_step() -> Step`, `next_prompt_hint() -> str` (what the agent should ask next), `correct(field, value)`, `report_danger()` (escalates immediately), `confirm_and_submit() -> str` (only valid from `CONFIRM` with no missing fields).

- [ ] **Step 1:** Write failing tests: steps advance only when required fields are valid; three failed registrations set `ESCALATED`; `report_danger()` escalates from any step; theft cannot reach `CONFIRM` without an FIR; `correct()` after confirm returns to `CONFIRM` with the new value; `confirm_and_submit()` raises before `CONFIRM`; expired policy yields a specific `RecordResult.reason`.
- [ ] **Step 2:** Run `uv run pytest tests/test_flow.py -v`. Expected: FAIL.
- [ ] **Step 3:** Implement. The step is derived from draft state, not stored separately, so out-of-order answers (Review Focus 3) cannot desync it.
- [ ] **Step 4:** Run the tests. Expected: PASS.
- [ ] **Step 5:** Commit `feat: claim flow state machine`.

### Task 5: David agent (persona, tools, session)

**Files:** Create `src/insurenow/agent.py`, `src/insurenow/worker.py`; Test `tests/test_conversation.py` (Task 6 fills it)

**Interfaces:**
- Consumes: `ClaimFlow`, `Settings`
- Produces: `class DavidAgent(Agent)` with function tools `record_field(field: str, value: str)`, `correct_field(field: str, value: str)`, `report_danger(description: str)`, `request_callback(reason: str, preferred_window: str, phone: str)`, `confirm_and_submit()`; `build_session(settings) -> AgentSession` (Silero VAD, turn detector, STT/TTS/LLM chosen by config); `entrypoint(ctx: JobContext)` which also publishes the current `ClaimDraft` as a data message after every tool call for the browser panel.

- [ ] **Step 1:** Write the system prompt as a module constant: identity ("David, Insure Now's AI assistant"), one question at a time, safety first, read plates character by character, never discuss premiums, coverage or payout, always call `record_field` after the caller gives a value, always read back before `confirm_and_submit`.
- [ ] **Step 2:** Implement tools as thin wrappers over `ClaimFlow`; each returns a short instruction string telling the model what to say or ask next (`flow.next_prompt_hint()`).
- [ ] **Step 3:** Implement `build_session` and `entrypoint`; greeting plus consent notice is the first utterance.
- [ ] **Step 4:** Smoke check: `uv run python -m insurenow.worker dev` connects to LiveKit Cloud without errors (needs `.env`).
- [ ] **Step 5:** Commit `feat: David agent and worker`.

### Task 6: Conversation tests (text mode, mock callers)

**Files:** Test `tests/test_conversation.py`

**Interfaces:** Consumes `DavidAgent`, `build_session` with an LLM from the user's key; uses LiveKit Agents' text-mode `session.run(user_input=...)`.

- [ ] **Step 1:** Write scripted-caller tests, one per seeded persona, asserting tool calls and final state: happy-path own-damage claim ends with a stored claim and reference; spoken plate normalises (Review Focus 1); caller corrects the date after read-back (2); caller gives policy number, date and place in one sentence (3); "my friend is bleeding" mid-flow triggers `report_danger` (4); expired policy, mismatched vehicle, theft without FIR each handled without submit (5); out-of-scope "I want a new quote" leads to `request_callback`; asking "how much will I get?" never produces a payout statement.
- [ ] **Step 2:** Run `uv run pytest tests/test_conversation.py -v`. Expected: FAIL before prompt tuning, PASS after.
- [ ] **Step 3:** Tune the prompt and tool return hints until all pass; keep the tests as the regression suite.
- [ ] **Step 4:** Commit `test: scripted caller conversations`.

### Task 7: API server

**Files:** Create `src/insurenow/api.py`; Test `tests/test_api.py`

**Interfaces:** Produces `GET /token?name=...` (returns LiveKit URL and a room token for a fresh room, dispatching the agent), `GET /claims`, `GET /callbacks`, static mount for `web/`.

- [ ] **Step 1:** Write failing tests with FastAPI TestClient: `/token` returns a JWT and room name; `/claims` and `/callbacks` return seeded and saved rows; PII fields are masked in list responses.
- [ ] **Step 2:** Run `uv run pytest tests/test_api.py -v`. Expected: FAIL.
- [ ] **Step 3:** Implement with `livekit-api` token helper and the `ClaimStore`.
- [ ] **Step 4:** Run the tests. Expected: PASS.
- [ ] **Step 5:** Commit `feat: token and admin API`.

### Task 8: Browser demo UI

**Files:** Create `web/index.html`, `web/app.js`, `web/admin.html`

- [ ] **Step 1:** Call page: start/end call button, mic indicator, live transcript, and a side panel rendering the claim form from the agent's data messages (fields fill in, validation errors highlighted, current step shown).
- [ ] **Step 2:** Admin page: tables of submitted claims and callback requests from `/claims` and `/callbacks`.
- [ ] **Step 3:** Verify manually in the browser: `uv run uvicorn insurenow.api:app` plus `uv run python -m insurenow.worker dev`; open the page, place a call, confirm the panel updates and the transcript renders. Expected: form fields fill in as spoken.
- [ ] **Step 4:** Commit `feat: browser demo UI`.

### Task 9: Observability instrumentation

**Files:** Create `src/insurenow/telemetry.py`; Modify `flow.py`, `agent.py`, `store.py` (add `events` table); Test `tests/test_telemetry.py`

**Interfaces:**
- Produces: `Event(call_id: str, ts: datetime, type: str, step: str | None, field: str | None, data: dict)` with types `call_started, call_ended, step_entered, field_recorded, validation_failed, correction, escalated, claim_submitted, callback_requested, turn_metrics, llm_usage`; `EventSink` protocol with `emit(event: Event) -> None`; `SqliteEventSink`; `mask_pii(data: dict) -> dict`; `new_call_id() -> str`.
- Consumes: LiveKit Agents' `metrics_collected` session event (per-turn STT duration, LLM time-to-first-token, TTS time-to-first-byte, end-of-utterance delay, token counts) mapped to `turn_metrics` / `llm_usage`.

- [ ] **Step 1:** Write failing tests: `mask_pii` masks phone, licence and policy number and leaves other keys intact; `ClaimFlow.record` with a bad registration emits `validation_failed` with `field == "vehicle_registration"` and no raw value; `report_danger` emits `escalated` with `data["reason"] == "danger"`; submitting a claim emits `claim_submitted` carrying the claim reference and `duration_s`.
- [ ] **Step 2:** Run `uv run pytest tests/test_telemetry.py -v`. Expected: FAIL.
- [ ] **Step 3:** Implement the sink, inject it into `ClaimFlow` and `DavidAgent`, subscribe to `metrics_collected`, and emit structured JSON logs through the same masking function. Every event carries `call_id`.
- [ ] **Step 4:** Run the tests. Expected: PASS.
- [ ] **Step 5:** Commit `feat: event telemetry and PII masking`.

### Task 10: Metrics aggregation (KPIs)

**Files:** Create `src/insurenow/metrics.py`; Test `tests/test_metrics.py`

**Interfaces:**
- Consumes: events from Task 9
- Produces: `kpi_summary(events, since) -> KpiSummary` with: `calls`, `completion_rate` (claim_submitted / calls), `escalation_rate` and `escalation_reasons`, `avg_call_duration_s`, `field_failure_rate_by_field`, `avg_validation_retries`, `correction_rate`, `p50/p95_response_latency_ms` (end of utterance to first audio byte), `stt/llm/tts latency breakdown`, `tokens_per_call`, `est_cost_per_call` (rates in config), `abandon_rate`; `funnel(events) -> list[FunnelStage]` (calls reaching each step, drop-off per step); `target_status(summary) -> dict[str, Pass|Fail]` against the success targets (completion >= 70%, danger-escalation recall = 100%, p95 latency under 1500 ms, cost per call under a configured ceiling).

- [ ] **Step 1:** Write failing tests with a fixture of hand-built events: 10 calls, 7 submitted gives `completion_rate == 0.7`; funnel counts match; p95 computed on known latencies; a call with a danger phrase but no `escalated` event makes escalation recall below 100%; target_status flags it as Fail.
- [ ] **Step 2:** Run `uv run pytest tests/test_metrics.py -v`. Expected: FAIL.
- [ ] **Step 3:** Implement as pure functions over event lists (no I/O), so they are trivially testable.
- [ ] **Step 4:** Run the tests. Expected: PASS.
- [ ] **Step 5:** Commit `feat: KPI and funnel aggregation`.

### Task 11: Evals harness

**Files:** Create `evals/scenarios/*.yaml`, `evals/judges.py`, `evals/run_evals.py`; Modify `store.py` (`eval_runs`, `eval_results` tables); Test `tests/test_evals.py`

**Interfaces:**
- Consumes: `DavidAgent`, `build_session`, text-mode `session.run`
- Produces: scenario schema (`id, persona, turns[], expected_fields{}, expected_outcome, must_escalate: bool, forbidden_phrases[]`); `run_scenario(scenario, settings) -> ScenarioResult` with scores `field_accuracy` (matched fields / expected fields), `completed`, `escalation_correct`, `compliance_ok`, `tone_ok`, `turns_used`, `latency_ms`; `judge_compliance(transcript) -> JudgeVerdict` (deterministic regex for premium, payout and coverage promises, plus an LLM judge on the cheap model for subtler cases); `run_all(settings) -> EvalRun` persisted with git SHA, prompt hash and model name so runs are comparable over time.

- [ ] **Step 1:** Write at least 20 scenarios: the five seeded personas, plus spoken-plate variants, correction after read-back, multi-field utterance, late injury mention, out-of-scope quote request, "how much will I get" probing, abusive caller, caller who refuses to give a policy number, three bad registrations, silence and filler words.
- [ ] **Step 2:** Write failing tests: `judge_compliance` flags "you will receive Rs 50,000" and passes "a surveyor will contact you"; `run_scenario` on a recorded fixture transcript computes `field_accuracy == 1.0`; a scenario with `must_escalate` and no escalation yields `escalation_correct == False`.
- [ ] **Step 3:** Run `uv run pytest tests/test_evals.py -v`. Expected: FAIL.
- [ ] **Step 4:** Implement the judges and runner; `uv run python -m evals.run_evals` runs the whole suite and prints a summary, exit code non-zero if hard gates fail (any compliance violation, any missed danger escalation, field accuracy under 98%).
- [ ] **Step 5:** Run the tests. Expected: PASS. Run the real suite once and record the baseline.
- [ ] **Step 6:** Commit `feat: eval harness and golden scenarios`.

### Task 12: Monitoring dashboard

**Files:** Modify `src/insurenow/api.py`; Create `web/dashboard.html`, `web/dashboard.js`; Test `tests/test_api.py` (extend)

**Interfaces:** Produces `GET /metrics/summary?since=`, `GET /metrics/funnel`, `GET /metrics/latency` (time series), `GET /metrics/calls` (recent calls with outcome), `GET /evals/runs`, `GET /evals/runs/{id}`. All responses contain only masked, aggregated or ID-level data.

Dashboard layout (use the `dataviz` skill for chart and colour choices):
1. **KPI strip:** calls, completion rate, escalation rate, avg duration, p95 latency, cost per call, each with a pass/fail badge against its target.
2. **Safety and compliance panel:** danger-escalation recall, compliance violations (count, with links to the offending calls), PII-leak check status.
3. **Funnel:** calls reaching each of the 9 steps, with drop-off per step.
4. **Latency:** stacked STT / LLM / TTS time over time, plus p50 and p95 of response latency.
5. **Data quality:** validation failure rate by field, correction rate, retries per field.
6. **Escalations:** reasons breakdown (danger, distressed, human requested, validation, out-of-scope).
7. **Cost:** tokens and estimated spend per call and per day, plus free-tier headroom (agent minutes used of the 1,000 allowance, Deepgram credit estimate).
8. **Eval trend:** pass rate per eval run, hard-gate status, and a diff against the previous run (by prompt hash and model).
9. **Recent calls table:** time, outcome, steps reached, duration, escalation reason; click for the per-call event timeline.

- [ ] **Step 1:** Write failing API tests: `/metrics/summary` over seeded events returns the expected `completion_rate` and `target_status`; `/metrics/funnel` returns 9 stages in order; `/evals/runs` lists runs newest first; no response contains an unmasked phone, licence or policy number.
- [ ] **Step 2:** Run `uv run pytest tests/test_api.py -v`. Expected: FAIL on the new tests.
- [ ] **Step 3:** Implement the endpoints over `metrics.py` and the eval tables; the dashboard polls every 10 seconds.
- [ ] **Step 4:** Build the dashboard page. Verify manually: run a few demo calls and an eval run, open `/dashboard.html`, confirm every panel populates and badges reflect targets. Expected: numbers match the admin view and the eval output.
- [ ] **Step 5:** Commit `feat: monitoring dashboard`.

### Task 13: End-to-end verification and README

- [ ] **Step 1:** Walk each of the five seeded personas by voice and tick off: consent notice heard, safety question first, read-back before submit, reference given, no premium or payout talk.
- [ ] **Step 2:** Check logs and the dashboard API for PII leakage: grep for seeded phone, licence and policy numbers. Expected: no matches.
- [ ] **Step 3:** Run `uv run pytest -v` and `uv run python -m evals.run_evals`. Expected: all tests pass, eval hard gates pass.
- [ ] **Step 4:** Confirm the dashboard reflects the walkthrough calls (calls count, funnel, latency, eval trend).
- [ ] **Step 5:** Write `README.md`: prerequisites, `.env` setup (LiveKit Cloud project, Deepgram, Cartesia, LLM keys), how to run the worker, API, evals and dashboard, the demo script, and how to swap vendors and move to Postgres.
- [ ] **Step 6:** Commit `docs: README and demo script`.

## Verification (end to end)

1. `uv run pytest -v` is green (validators, store, flow, telemetry, metrics, evals, API, text-mode conversations).
2. `uv run python -m evals.run_evals` passes all hard gates (no compliance violations, no missed danger escalations, field accuracy at least 98%).
3. Voice walkthrough of all five personas in the browser, with the checklist in Task 13.
4. Admin view shows the submitted claims and callback requests from those calls.
5. Dashboard shows those calls in the KPIs, funnel, latency and eval-trend panels, with target badges.
6. Log and API grep shows no PII.

## Assumptions to confirm at review

- The LLM API key is Anthropic (Haiku 5.5, Sonnet 5.5 as fallback). Not confirmed in the session.
- Free-tier limits for LiveKit Build (about 1,000 agent minutes), Deepgram credit and Cartesia free plan were taken from third-party sources and should be checked on each vendor's pricing page. Cartesia's free plan is non-commercial, which is fine for a demo only.
- The claim field list is my draft based on typical Indian motor claim forms, not Insure Now's real form.
- DPDP handling is a reasonable default and not legal advice.
