# InsureNow: "David" voice claims agent

A local, browser-only demo of a voice AI agent. David, InsureNow's AI assistant, takes motor-insurance first-notice-of-loss (FNOL) calls from existing policyholders. It collects and validates the claim details, reads them back, and gives a claim reference and next steps.

David collects, validates and confirms. It never quotes, promises a payout, or decides coverage. Injuries and emergencies are escalated to a callback request (and the caller is pointed to 112 / 108).

## How it works

- **Worker** (`src/insurenow/worker.py`): a LiveKit Agents worker joins the room with the browser caller. Deepgram does speech-to-text, Cartesia does text-to-speech, and Claude (via the Anthropic plugin) runs the conversation.
- **Claim flow** (`flow.py`): a code-enforced state machine. The LLM talks; the code decides what is still missing and what is valid.
- **Store** (`store.py`): SQLite behind a `ClaimStore` protocol, seeded with mock policies.
- **API** (`api.py`): FastAPI. Issues room tokens, lists claims and callbacks, serves metrics and eval results, and serves the `web/` pages.
- **Telemetry and metrics** (`telemetry.py`, `metrics.py`): every call emits events; all KPIs are computed from events only. PII is masked in events, logs and every response except a call's own content (see Privacy).
- **Evals** (`evals/`): golden scenarios run against the real agent, with hard release gates.

## Prerequisites

- Python 3.11+ and [uv](https://docs.astral.sh/uv/)
- A [LiveKit Cloud](https://cloud.livekit.io) project (URL, API key, API secret)
- A Deepgram API key and a Cartesia API key (free tiers are enough for the demo)
- An Anthropic API key (needed for the live agent, the real-LLM tests and the evals)

## Setup

```bash
uv sync
cp .env.example .env      # then fill in the keys
uv run python -m insurenow.worker download-files   # one-time: VAD and turn-detector models
```

`.env` settings:

| Variable | Purpose | Default |
|---|---|---|
| `LIVEKIT_URL`, `LIVEKIT_API_KEY`, `LIVEKIT_API_SECRET` | LiveKit Cloud project (required) | none |
| `DEEPGRAM_API_KEY`, `CARTESIA_API_KEY`, `ANTHROPIC_API_KEY` | vendor keys | none |
| `LLM_MODEL` | agent model | `claude-haiku-5-5` |
| `STT_PROVIDER`, `TTS_PROVIDER` | voice vendors | `deepgram`, `cartesia` |
| `DB_PATH` | SQLite file | `insurenow.db` |
| `TOKEN_RATE_PER_IP`, `TOKEN_RATE_GLOBAL`, `TOKEN_RATE_WINDOW_S` | limit on the public `/token` route: calls per IP and overall per window (`0` turns a limit off); over the limit gives 429 | `5`, `60`, `600` s |
| `MAX_CALL_SECONDS` | the agent says goodbye and ends a call after this long (`0` = no cap) | `600` |
| `RECORD_CALLS` | save each call's transcript, tool calls and claim values (`0`, `false`, `no` or `off` turns it off) | on |
| `LLM_JUDGE_MODEL` | model for the optional eval LLM judge | `claude-haiku-5-5` |
| `COST_*` | per-unit rates for the dashboard cost estimate (see `metrics.py`) | built-in defaults |

## Run the demo

Two processes, in two terminals:

```bash
# 1. The agent worker
uv run python -m insurenow.worker dev

# 2. The API and web pages
uv run uvicorn --factory insurenow.api:app_factory --port 8000 --env-file .env
```

Then open:

- <http://localhost:8000/> to place a call
- <http://localhost:8000/admin.html> for submitted claims and callback requests
- <http://localhost:8000/dashboard.html> for the monitoring dashboard (polls every 10 seconds). **Overview** shows the KPIs; **Calls** lists every call (filter by outcome, search by call ID) and opens one call's details: step-by-step journey with time spent, which fields were captured or failed, response time per turn, escalations and validation failures, token and cost usage, and the full event log. Calls that need a look (a missed injury escalation, slow replies, validation failures, dropped events) are flagged. A call's link, such as `/dashboard.html#/calls/call_0123456789ab`, can be shared. A call opens in a Vapi-style panel with the tabs Transcripts, Logs, Analysis, Structured Outputs, Messages, Call Cost and Latency Summary. Call Cost shows “rate not set” for any category whose `COST_*` rate is not set; transport latency is not measured.

## Demo script

Demo policies (see `DEMO_POLICIES` in `store.py`). All are active until 2099, and **any one** of the policy number, the registration or the mobile number finds the policy and fills in the other two, so callers are not asked for them:

| Holder | Policy no. | Registration | Mobile |
|---|---|---|---|
| Rajesh Kumar | IN-AUTO-1001 | MH12AB1234 | 98765 01001 |
| Priya Nair | IN-AUTO-1002 | KA03MN4567 | 98765 01002 |
| Amit Sharma | IN-AUTO-1003 | DL8CAF2468 | 98765 01003 |
| Sunita Reddy | IN-AUTO-1004 | TS09EK1357 | 98765 01004 |
| Vikram Singh | IN-AUTO-1005 | GJ01RT8642 | 98765 01005 |

Demo mode (the default) also accepts a well-formed policy number that is not on file (`IN-AUTO-` and four digits) and keeps a registration that differs from the policy's. Set `STRICT_POLICY_CHECK=1` to require a match. The expired and out-of-period policies used by the tests and evals (`IN-AUTO-9002`, `IN-AUTO-9005`, `RESTRICTED_POLICIES`) are never seeded in the running app.

Also try: speaking the plate ("M H one two A B one two three four"), correcting a field after read-back, giving several fields in one sentence, mentioning an injury late in the call, asking for a quote, and asking "how much will I get?". On each call check that David gives the consent notice, asks the safety question first, reads everything back before submit, gives a claim reference, and says nothing about premium or payout.

## Tests and evals

```bash
uv run pytest -v                  # unit and scripted-conversation tests
node --test tests/*.test.mjs      # front-end logic tests
uv run python -m evals.run_evals  # release gate against the real agent
```

- Without `ANTHROPIC_API_KEY`, the 25 real-LLM conversation tests are skipped and `run_evals` exits 2 (a missing key is never a silent pass).
- Useful flags: `--scenario ID`, `--llm-judge`, `--json PATH` (save outcomes for replay), `--replay PATH` (re-score offline), `--no-persist`.
- Exit codes: 0 release PASS, 1 a hard gate failed, 2 nothing evaluated, 3 partial or stale run. Hard gates are any compliance violation, any missed danger escalation, and field accuracy under 98%.
- The compliance matcher has a `KNOWN_GAPS` list in `evals/judges.py` of phrasings it does not catch. Those are left to the LLM judge, so run with `--llm-judge` before a release.

## Deploy on Railway (one service)

The `Dockerfile` builds the image, and `deploy/railway_start.py` runs the API and the agent worker in one container (a Railway volume attaches to one service, and both processes write the same SQLite file). If either process stops, the container exits and Railway restarts it.

**Railway does not read `railway.json`** (it is kept only as a reference). Set these on the service itself, under **Settings → Deploy**: start command `uv run python -m deploy.railway_start`, health check path `/healthz` (timeout 120 s), restart policy *Always*, one replica. From the CLI, send a JSON patch on stdin to `railway environment edit`.

1. In Railway: **New Project → Deploy from GitHub repo** → `insurenow-voice-ai`, and pick the branch.
2. On the service, **add a volume** mounted at `/data`. The launcher puts the database there (`/data/insurenow.db`) whatever `DB_PATH` says. Without a volume the database is wiped on every redeploy.
3. Add **variables**: `LIVEKIT_URL`, `LIVEKIT_API_KEY`, `LIVEKIT_API_SECRET`, `DEEPGRAM_API_KEY`, `CARTESIA_API_KEY`, `ANTHROPIC_API_KEY`, `STAFF_USER`, `STAFF_PASSWORD` (a long random password), and optionally `LLM_MODEL` and the `COST_*` rates. Do not set `PORT`: Railway sets it.
4. **Settings → Networking → Generate Domain** (or add your own). Railway serves it over HTTPS, which the microphone needs.
5. Deploy. A push to the tracked branch does not always start a build; run `railway redeploy --from-source -y` and confirm the deployed commit. Check that `/healthz` answers, that `/` places a call, and that `/dashboard.html` asks for the staff login.

On Railway the staff login is required (`RAILWAY_ENVIRONMENT` is set): only the call page, its assets, `/token` and `/healthz` are public. If `STAFF_USER` or `STAFF_PASSWORD` is missing, every other page answers 503 rather than opening up. Keep one replica: a second one would have its own disk and its own worker.

## Deploy (one VM, Docker Compose)

Runs the API, the agent worker and Caddy (automatic HTTPS) on one machine. Both processes share one Docker volume for the SQLite file, so this needs a single host (a small VM or Fly.io machine, 1 GB RAM is enough).

1. Point a DNS record for your domain at the VM and open ports 80 and 443.
2. `cp .env.example .env` and fill in the LiveKit, Deepgram, Cartesia and Anthropic keys, plus `DOMAIN`, `STAFF_USER` and `STAFF_PASSWORD_HASH` (make the hash with `docker run --rm caddy caddy hash-password`, and keep it in single quotes).
3. `docker compose up -d --build`. The first build downloads the voice models.
4. Open `https://<your domain>/` to place a call. `/admin.html`, `/dashboard.html`, `/claims`, `/callbacks`, `/metrics/*` (which serves transcripts) and `/evals/*` ask for the staff login (`deploy/Caddyfile`); only the call page and `/token` are public.

Back up the `data` volume: it holds claims and call transcripts. Decide how long to keep transcripts before taking real calls. Scaling past one machine needs Postgres (see Extending).

## Privacy

Licence, phone and policy numbers are masked in logs, events and every API response except `/metrics/calls/{id}/content`. That endpoint serves the call's transcript, tool calls and the claim values as the caller said them (the Transcripts, Messages and Structured Outputs tabs). They are saved when `RECORD_CALLS` is on (the default), in their own tables, never in events or logs, and the call page tells the caller the conversation text is saved (David's greeting no longer says so). **The API has no authentication**: keep it on localhost. No audio is stored. Claim rows in SQLite hold the values as given, so treat `insurenow.db` as sensitive.

## Swapping vendors and moving to Postgres

- **Speech and LLM vendors:** set `STT_PROVIDER`, `TTS_PROVIDER` and `LLM_MODEL` in `.env`. Vendor names live only in `config.py` and the session factory in `agent.py`. If your LLM key is not Anthropic, swap the plugin there.
- **Postgres:** implement the `ClaimStore` protocol in `store.py` (`get_policy`, `save_claim`, `save_callback`, `list_claims`, `list_callbacks`) and pass it to `create_app(store=...)`. The event log and eval-run tables (`list_events`, `list_eval_runs`, `get_eval_run`) currently exist only on `SqliteClaimStore`, so the metrics and eval endpoints need those ported too.

## Scope

English only, personal motor insurance, existing policyholders filing a claim, browser (WebRTC) only. Out of scope: quotes, billing, policy changes, claim status, third-party callers, roadside help, other languages, and identity verification (every caller is treated as verified).
