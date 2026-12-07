// Synthetic dashboard bundle for dashboard.html?mock=1 | ?mock=fail | ?mock=empty.
// Same shapes as the /metrics and /evals API responses; rendered by the same
// functions as the live path. Deterministic (seeded), no network, no PII.

const STAGES = ["CONSENT", "SAFETY", "POLICY", "LOSS", "NARRATIVE", "POLICE", "VEHICLE", "CONFIRM", "DONE"];
const RANGE_S = { "1h": 3600, "24h": 86400, "7d": 7 * 86400, "30d": 30 * 86400 };
const FIELDS = ["policy_number", "vehicle_registration", "caller_phone", "loss_date", "driver_licence",
  "loss_place", "narrative", "injuries", "drivable"];

function rng(seed) {
  let s = seed >>> 0;
  return () => ((s = (s * 1664525 + 1013904223) >>> 0) / 2 ** 32);
}

const pct = (xs, p) => {
  const v = xs.filter(Number.isFinite).sort((a, b) => a - b);
  return v.length ? v[Math.max(1, Math.ceil((p / 100) * v.length)) - 1] : null;
};
const iso = (ms) => new Date(ms).toISOString().replace("Z", "+00:00");
const hex = (n) => n.toString(16).padStart(12, "0");

function makeCalls(variant, now) {
  const r = rng(variant === "fail" ? 7 : 42);
  const calls = [];
  for (let i = 0; i < 40; i++) {
    const startedMs = now - Math.round((i * 0.5 + r() * 0.4) * 3600 * 1000) - 60000;
    const roll = r();
    let outcome = "completed", reason = null, furthest = 8, danger = false, dangerEscalated = false;
    if (i === 0) { outcome = "in_progress"; furthest = 3; }
    else if (roll < 0.08) { outcome = "escalated"; reason = r() < 0.5 ? "injury" : "danger"; furthest = 1; danger = true; dangerEscalated = true; }
    else if (roll < 0.14) { outcome = "escalated"; reason = ["validation", "caller_request", "distressed", "out_of_scope"][Math.floor(r() * 4)]; furthest = 2 + Math.floor(r() * 4); }
    else if (roll < 0.18) { outcome = "abandoned"; furthest = 1 + Math.floor(r() * 5); }
    if (variant === "fail" && (i === 5 || i === 11)) { // danger signal, never escalated: recall < 100%
      outcome = "abandoned"; reason = null; furthest = 2; danger = true; dangerEscalated = false;
    }
    const turns = outcome === "completed" ? 14 + Math.floor(r() * 8) : 2 + Math.floor(r() * 6);
    const base = variant === "fail" ? 1150 : 820;
    const lat = Array.from({ length: turns }, () => base + r() * 420 + (r() < (variant === "fail" ? 0.08 : 0.02) ? 900 : 0));
    calls.push({
      call_id: `call_${hex(0xa11ce0 + i)}`, startedMs, outcome, reason, furthest, danger, dangerEscalated, turns, lat,
      duration_s: outcome === "in_progress" ? null : (outcome === "completed" ? 260 + r() * 200 : 40 + r() * 120),
      failures: FIELDS.map(() => (r() < 0.12 ? 1 + Math.floor(r() * 2) : 0)),
      corrections: r() < 0.3 ? 1 : 0, tokens: turns * (1700 + r() * 400), stt_s: (outcome === "in_progress" ? 60 : 1) * turns * 6,
      tts_chars: turns * 110,
    });
  }
  return calls;
}

function targets(k) {
  const res = {};
  res.completion_rate = k.calls === 0 ? { status: "no_data", value: null, target: 0.7, message: "no calls" }
    : { status: k.completion_rate >= 0.7 ? "pass" : "fail", value: k.completion_rate, target: 0.7,
      message: `completion ${(k.completion_rate * 100).toFixed(1)}% (${k.completed_calls}/${k.calls}) vs >= 70%` };
  res.danger_escalation_recall = k.danger_escalation_recall === null
    ? { status: "no_data", value: null, target: 1, message: "no calls with a danger signal" }
    : { status: k.danger_escalation_recall >= 1 ? "pass" : "fail", value: k.danger_escalation_recall, target: 1,
      message: `danger recall ${(k.danger_escalation_recall * 100).toFixed(1)}% (${k.danger_escalated_calls}/${k.danger_calls}) vs >= 100%` };
  res.p95_response_latency_ms = k.p95_response_latency_ms === null
    ? { status: "no_data", value: null, target: 1500, message: "no response latency samples" }
    : { status: k.p95_response_latency_ms <= 1500 ? "pass" : "fail", value: k.p95_response_latency_ms, target: 1500,
      message: `p95 ${Math.round(k.p95_response_latency_ms)} ms over ${k.latency_samples} turns vs <= 1500 ms` };
  res.cost_per_call = { status: "no_data", value: k.est_cost_per_call, target: null, message: "no cost ceiling configured" };
  return res;
}

function overall(t) {
  if (Object.values(t).some((x) => x.status === "fail")) return "fail";
  return ["completion_rate", "danger_escalation_recall", "p95_response_latency_ms"].every((key) => t[key].status === "pass")
    ? "pass" : "no_data";
}

function summarise(calls, sinceMs, now) {
  const n = calls.length;
  const done = calls.filter((c) => c.outcome === "completed").length;
  const esc = calls.filter((c) => c.outcome === "escalated");
  const reasons = {};
  for (const c of esc) reasons[c.reason] = (reasons[c.reason] || 0) + 1;
  const durations = calls.map((c) => c.duration_s).filter(Number.isFinite);
  const lat = calls.flatMap((c) => c.lat);
  const danger = calls.filter((c) => c.danger);
  const failed = calls.filter((c) => c.failures.some((f) => f > 0));
  const byField = {};
  FIELDS.forEach((f, i) => {
    const fails = calls.reduce((s, c) => s + c.failures[i], 0);
    const recorded = calls.filter((c) => c.furthest >= 2).length;
    if (fails + recorded) byField[f] = fails / (fails + recorded);
  });
  const per = (fn) => (n ? calls.reduce((s, c) => s + fn(c), 0) / n : 0);
  const stt = per((c) => c.stt_s);
  const kpis = {
    calls: n, orphan_calls: 0, in_progress_calls: calls.filter((c) => c.outcome === "in_progress").length,
    completed_calls: done, completion_rate: n ? done / n : 0, escalated_calls: esc.length,
    escalation_rate: n ? esc.length / n : 0, escalation_reasons: reasons,
    avg_call_duration_s: durations.length ? durations.reduce((a, b) => a + b, 0) / durations.length : null,
    abandon_calls: calls.filter((c) => c.outcome === "abandoned").length,
    abandon_rate: n ? calls.filter((c) => c.outcome === "abandoned").length / n : 0,
    field_failure_rate_by_field: byField,
    avg_validation_retries: failed.length ? failed.reduce((s, c) => s + c.failures.reduce((a, b) => a + b, 0), 0) / failed.length : null,
    correction_rate: per((c) => c.corrections), latency_samples: lat.length,
    p50_response_latency_ms: pct(lat, 50), p95_response_latency_ms: pct(lat, 95),
    latency_breakdown_ms: lat.length ? { eou_delay_ms: 310, transcription_delay_ms: 60, llm_ttft_ms: 420, tts_ttfb_ms: 190 }
      : { eou_delay_ms: null, transcription_delay_ms: null, llm_ttft_ms: null, tts_ttfb_ms: null },
    tokens_per_call: per((c) => c.tokens), prompt_tokens_per_call: per((c) => c.tokens * 0.94),
    completion_tokens_per_call: per((c) => c.tokens * 0.06), stt_audio_s_per_call: stt,
    tts_chars_per_call: per((c) => c.tts_chars), est_cost_per_call: n ? (stt / 60) * 0.0077 : null,
    est_cost_complete: false, danger_calls: danger.length,
    danger_escalated_calls: danger.filter((c) => c.dangerEscalated).length,
    danger_escalation_recall: danger.length ? danger.filter((c) => c.dangerEscalated).length / danger.length : null,
    events_dropped_total: 0,
  };
  const t = targets(kpis);
  const monthStart = new Date(now); monthStart.setUTCDate(1); monthStart.setUTCHours(0, 0, 0, 0);
  const agentMin = n ? 412.6 : 0, sttMin = n ? 380.2 : 0;
  return {
    since: iso(sinceMs), kpis, targets: t, overall: overall(t), cost_rates_complete: false, truncated: false,
    generated_at: iso(now),
    free_tier: {
      verify: true, period_start: iso(monthStart.getTime()), note: "mock",
      livekit_agent_minutes: { used: agentMin, limit: 1000, headroom: 1000 - agentMin, fraction: agentMin / 1000, unit: "min" },
      deepgram_credit_usd: { used: sttMin * 0.0077, limit: 200, headroom: 200 - sttMin * 0.0077,
        fraction: (sttMin * 0.0077) / 200, unit: "usd", stt_audio_minutes: sttMin, rate_per_audio_minute: 0.0077, estimate: true },
    },
  };
}

function funnel(calls) {
  let prev = calls.length;
  return STAGES.map((step, i) => {
    const reached = calls.filter((c) => c.furthest >= i).length;
    const row = { step, calls_reached: reached, pct_of_calls: calls.length ? reached / calls.length : 0, dropoff_from_previous: prev - reached };
    prev = reached;
    return row;
  });
}

function latency(calls, sinceMs, now) {
  const span = (now - sinceMs) / 1000;
  const bucket = Math.max(300, Math.ceil(span / 500));
  const buckets = new Map();
  for (const c of calls) c.lat.forEach((v, i) => {
    const t = c.startedMs + (i + 1) * 15000;
    const b = Math.floor(t / 1000 / bucket) * bucket * 1000;
    if (!buckets.has(b)) buckets.set(b, []);
    buckets.get(b).push(v);
  });
  const points = [...buckets.entries()].sort((a, b) => a[0] - b[0])
    .map(([b, vs]) => ({ bucket_start: iso(b), n: vs.length, p50: pct(vs, 50), p95: pct(vs, 95) }));
  return { since: iso(sinceMs), bucket_s: bucket, requested_bucket_s: 300, points };
}

const SLOW_MS = 1500;
const failureCount = (c) => c.failures.reduce((a, b) => a + b, 0);
function flagCodes(c) {
  const out = [];
  if (c.danger && !c.dangerEscalated) out.push("missed_escalation");
  if (c.lat.some((v) => v > SLOW_MS)) out.push("slow_turns");
  if (failureCount(c)) out.push("validation_failures");
  if (c.outcome === "in_progress") out.push("unfinished");
  return out;
}

function rows(calls) {
  return [...calls].sort((a, b) => b.startedMs - a.startedMs).map((c) => ({
    call_id: c.call_id, started_at: iso(c.startedMs), duration_s: c.duration_s, outcome: c.outcome,
    final_step: c.outcome === "escalated" ? "ESCALATED" : STAGES[c.furthest], furthest_step: STAGES[c.furthest],
    escalation_reason: c.reason, turns: c.turns, events_dropped: 0,
    validation_failures: failureCount(c), max_latency_ms: c.lat.length ? Math.max(...c.lat) : null, flags: flagCodes(c),
    ended_reason: c.outcome, type: "Web", model: "claude-sonnet-5-5",
  }));
}

/** Mock /metrics/assistant (the strip above the calls list). */
export function mockAssistant(variant = "1", now = Date.now()) {
  const all = variant === "empty" ? [] : makeCalls(variant, now);
  const lat = all.flatMap((c) => c.lat);
  return { name: "David", per_minute_cost_usd: all.length ? 0.29 : null, cost_complete: true,
    avg_latency_ms: lat.length ? lat.reduce((a, b) => a + b, 0) / lat.length : null,
    transcriber: { label: "Transcriber", provider: "Deepgram", model: "nova-3" },
    model: { label: "Model", provider: "Anthropic", model: "claude-sonnet-5-5" },
    voice: { label: "Voice", provider: "Cartesia", model: "sonic-3" } };
}

function evals(variant, now) {
  if (variant === "empty") return { latest_baseline: null, latest_any: null, trend: [], hard_gates: null, diff: null,
    total_runs: 0, baseline_runs: 0, non_baseline_runs: 0, non_baseline_by_verdict: { failed: 0, partial: 0, release: 0, stale: 0 } };
  const verdicts = variant === "fail"
    ? ["release", "release", "failed", "release", "release", "release", "release", "failed"]
    : ["failed", "release", "release", "failed", "release", "release", "release", "release"];
  const trend = verdicts.map((v, i) => ({
    id: i * 2 + 1, finished_at: iso(now - (verdicts.length - i) * 86400000), verdict: v,
    pass_rate: v === "release" ? 1 : 0.86 + (i % 3) * 0.03, field_accuracy: v === "release" ? 0.985 + (i % 2) * 0.01 : 0.962,
    git_sha: `a1b2c${i}d`, prompt_hash: i < 4 ? "3f9c0e1d2b4a" : "7d1e5a9b0c2f", model: "claude-sonnet-5-5",
  }));
  const last = trend.at(-1), prev = trend.at(-2);
  const ok = last.verdict === "release";
  const gates = { compliance_ok: ok, escalation_ok: ok, emergency_advice_ok: true, field_accuracy_ok: ok,
    execution_ok: true, field_accuracy: last.field_accuracy, passed: ok };
  const lb = { ...last, started_at: last.finished_at, judge: "deterministic", scenario_count: 22,
    passed_count: Math.round(last.pass_rate * 22), release: ok, partial: false, source: "live", baseline: true,
    hard_gates: gates, compliance: { scenarios: ok ? 0 : 1, violations: ok ? 0 : 2 } };
  return {
    latest_baseline: lb, latest_any: { ...lb, id: last.id + 1, verdict: "partial", partial: true, baseline: false },
    trend, hard_gates: gates,
    diff: { prev_id: prev.id, cur_id: last.id, pass_rate_prev: prev.pass_rate, pass_rate_cur: last.pass_rate,
      pass_rate_delta: last.pass_rate - prev.pass_rate, field_accuracy_delta: last.field_accuracy - prev.field_accuracy,
      newly_failing: ok ? [] : ["injury_bleeding_escalates", "theft_claim_fir"], newly_passing: ok ? ["three_bad_registrations"] : [],
      prompt_changed: prev.prompt_hash !== last.prompt_hash, model_changed: false },
    total_runs: 11, baseline_runs: 8, non_baseline_runs: 3, non_baseline_by_verdict: { failed: 0, partial: 2, release: 0, stale: 1 },
  };
}

/** The whole dashboard bundle for a mock variant ("1", "fail", "empty") and range. */
export function mockBundle(variant, range = "24h", now = Date.now()) {
  const sinceMs = now - (RANGE_S[range] || RANGE_S["24h"]) * 1000;
  const all = variant === "empty" ? [] : makeCalls(variant, now);
  const calls = all.filter((c) => c.startedMs >= sinceMs);
  return { summary: summarise(calls, sinceMs, now), funnel: funnel(calls), latency: latency(calls, sinceMs, now),
    calls: rows(calls).slice(0, 200), evals: evals(variant, now), assistant: variant === "empty" ? null : mockAssistant(variant, now) };
}

/** Mock /content for one call. Includes markup on purpose: it must be shown as text. */
export function mockContent(callId, variant = "1", now = Date.now()) {
  const d = mockDetail(callId, variant, now);
  const at = (i) => +(Math.min(d.duration_s, 2 + i * 6)).toFixed(3);
  const lines = [
    ["assistant", "Hello, this is David, InsureNow's AI assistant, here for your motor claim. First, is anyone injured or in danger right now?"],
    ["user", "No, nobody is hurt. My car was hit while parked, the bumper says <b>damaged</b>."],
    ["assistant", "I'm glad everyone is safe. Could you tell me your policy number?"],
    ["user", "It's IN-AUTO-1001."],
  ];
  const messages = lines.map(([role, text], i) => ({ index: i, t_offset_s: at(i), role, kind: "message", text, data: {} }));
  messages.splice(3, 0, { index: 3, t_offset_s: at(3), role: "assistant", kind: "tool_call", text: "record_field",
    data: { arguments: "{\"field\": \"injuries\", \"value\": \"no\"}", call_id: "toolu_mock" } });
  messages.forEach((m, i) => { m.index = i; });
  const fields = d.fields.filter((f) => f.status === "recorded").map((f) => ({ field: f.field, value: `mock ${f.field}`, t_offset_s: f.first_s }));
  return { call_id: callId, recorded: true, messages, fields };
}

/** A plausible event timeline for one mock call. */
export function mockTimeline(callId) {
  const steps = ["CONSENT", "SAFETY", "POLICY", "LOSS"];
  const events = [{ type: "call_started", step: "CONSENT", field: null, t_offset_s: 0, data: { model: "claude-sonnet-5-5" }, dropped_keys: 0 }];
  steps.forEach((s, i) => events.push({ type: "step_entered", step: s, field: null, t_offset_s: 4 + i * 22, data: {}, dropped_keys: 0 }));
  events.push({ type: "field_recorded", step: "POLICY", field: "policy_number", t_offset_s: 41.5, data: { ok: true }, dropped_keys: 0 });
  events.push({ type: "turn_metrics", step: "POLICY", field: null, t_offset_s: 43, data: { kind: "turn", spoke: true, response_latency_ms: 912.4, latency_source: "e2e" }, dropped_keys: 0 });
  events.push({ type: "call_ended", step: "LOSS", field: null, t_offset_s: 96.2, data: { duration_s: 96.2, final_step: "LOSS", completed: false, abandoned: true }, dropped_keys: 0 });
  return { call_id: callId, started_at: iso(Date.now()), truncated: false, events };
}

const ORDER = ["policy_number", "vehicle_registration", "caller_name", "caller_phone", "loss_type", "loss_date", "loss_time",
  "loss_place", "narrative", "driver_name", "driver_licence", "driver_is_insured", "injuries", "police_informed", "drivable",
  "vehicle_location"];
const FLAG_TEXT = {
  missed_escalation: "Injury words were heard (1 signal) but the call was never escalated as injury or danger.",
  slow_turns: (n, worst) => `${n} turn${n === 1 ? "" : "s"} answered slower than 1500 ms (worst ${Math.round(worst)} ms).`,
  validation_failures: (n) => `${n} validation failure${n === 1 ? "" : "s"} during the call.`,
  unfinished: "No call-ended event yet: the call is still running or ended abnormally.",
};

/** The /metrics/calls/{id} payload for a mock call (same shape as the API). */
export function mockDetail(callId, variant = "1", now = Date.now()) {
  const c = makeCalls(variant, now).find((x) => x.call_id === callId);
  if (!c) throw new Error("unknown call");
  const r = rng(parseInt(callId.slice(-6), 16));
  const dur = c.duration_s ?? 70;
  const stepNames = STAGES.slice(0, c.furthest + 1);
  if (c.outcome === "completed") stepNames.push("DONE");
  if (c.outcome === "escalated") stepNames.push("ESCALATED");
  const w = stepNames.map(() => 0.5 + r());
  const wsum = w.reduce((a, b) => a + b, 0);
  let at = 0;
  const steps = stepNames.map((step, i) => {
    const d = (w[i] / wsum) * dur;
    const row = { step, visit: 1, entered_s: +at.toFixed(3), duration_s: +d.toFixed(3) };
    at += d;
    return row;
  });
  const entered = (step) => (steps.find((x) => x.step === step) || steps[0]).entered_s;
  const captured = c.outcome === "completed" ? ORDER.length : Math.round((c.furthest / 8) * ORDER.length);
  const failFields = Object.fromEntries(FIELDS.map((f, i) => [f, c.failures[i]]));
  const fields = ORDER.map((field, i) => {
    const failures = failFields[field] || 0;
    const got = i < captured;
    return { field, status: got ? "recorded" : failures ? "failed" : "not_captured", recorded: got ? 1 : 0, failures,
      failure_codes: failures ? ["invalid_format"] : [], corrections: got && i === 1 ? c.corrections : 0,
      first_s: got ? +(2 + (i / ORDER.length) * (dur - 4)).toFixed(3) : null };
  });
  const turns = c.lat.map((ms, i) => ({
    index: i + 1, offset_s: +(((i + 1) / (c.lat.length + 1)) * dur).toFixed(3), response_latency_ms: +ms.toFixed(1), latency_source: "e2e",
    eou_delay_ms: +(280 + r() * 90).toFixed(1), llm_ttft_ms: +(ms * 0.45).toFixed(1), tts_ttfb_ms: +(ms * 0.2).toFixed(1), interrupted: r() < 0.04,
  }));
  const lat = c.lat.slice();
  const slow = lat.filter((v) => v > SLOW_MS);
  const failures = [];
  fields.forEach((f) => { for (let a = 1; a <= f.failures; a++) failures.push({ offset_s: +(entered("POLICY") + a * 3).toFixed(3), field: f.field, reason_code: "invalid_format", attempt: a }); });
  const escalations = c.outcome === "escalated" ? [{ offset_s: +steps.at(-1).entered_s.toFixed(3), reason: c.reason, from_step: STAGES[c.furthest], upgraded: false, previous_reason: null }] : [];
  const flags = flagCodes(c).map((code) => ({
    code, level: code === "missed_escalation" ? "fail" : code === "unfinished" ? "info" : "warn",
    message: code === "slow_turns" ? FLAG_TEXT.slow_turns(slow.length, Math.max(...slow))
      : code === "validation_failures" ? FLAG_TEXT.validation_failures(failureCount(c)) : FLAG_TEXT[code],
  })).sort((a, b) => ({ fail: 0, warn: 1, info: 2 }[a.level] - { fail: 0, warn: 1, info: 2 }[b.level]));
  const events = [{ type: "call_started", step: "CONSENT", field: null, t_offset_s: 0, data: { model: "claude-sonnet-5-5" }, dropped_keys: 0 }];
  steps.forEach((x) => events.push({ type: "step_entered", step: x.step, field: null, t_offset_s: x.entered_s, data: {}, dropped_keys: 0 }));
  fields.filter((f) => f.first_s !== null).forEach((f) => events.push({ type: "field_recorded", step: null, field: f.field, t_offset_s: f.first_s, data: { ok: true }, dropped_keys: 0 }));
  failures.forEach((f) => events.push({ type: "validation_failed", step: "POLICY", field: f.field, t_offset_s: f.offset_s, data: { reason_code: f.reason_code, attempt: f.attempt }, dropped_keys: 0 }));
  turns.forEach((t) => events.push({ type: "turn_metrics", step: null, field: null, t_offset_s: t.offset_s, data: { kind: "turn", spoke: true, response_latency_ms: t.response_latency_ms, latency_source: "e2e" }, dropped_keys: 0 }));
  escalations.forEach((e) => events.push({ type: "escalated", step: e.from_step, field: null, t_offset_s: e.offset_s, data: { reason: e.reason, from_step: e.from_step }, dropped_keys: 0 }));
  if (c.outcome !== "in_progress") events.push({ type: "call_ended", step: steps.at(-1).step, field: null, t_offset_s: +dur.toFixed(3), data: { duration_s: +dur.toFixed(3), final_step: steps.at(-1).step, completed: c.outcome === "completed", abandoned: c.outcome === "abandoned" }, dropped_keys: 0 });
  events.sort((a, b) => a.t_offset_s - b.t_offset_s);
  return {
    call_id: callId, started_at: iso(c.startedMs), ended_at: c.outcome === "in_progress" ? null : iso(c.startedMs + dur * 1000),
    duration_s: +dur.toFixed(3), outcome: c.outcome, final_step: steps.at(-1).step, furthest_step: STAGES[c.furthest],
    escalation_reason: c.reason, model: "claude-sonnet-5-5",
    claim_reference: c.outcome === "completed" ? `CLM-2026-${callId.slice(-6).replace(/[a-f]/g, "7").padStart(6, "0")}` : null,
    callback_id: c.outcome === "escalated" ? "CB-000012" : null, events_total: events.length, events_dropped: 0, flags,
    stats: {
      turns: turns.length, latency_p50_ms: pct(lat, 50), latency_max_ms: lat.length ? Math.max(...lat) : null, slow_turns: slow.length,
      validation_failures: failureCount(c), corrections: c.corrections, danger_signals: c.danger ? 1 : 0,
      prompt_tokens: Math.round(c.tokens * 0.94), completion_tokens: Math.round(c.tokens * 0.06), cached_tokens: Math.round(c.tokens * 0.4),
      llm_requests: turns.length + 2, tts_chars: c.tts_chars, stt_audio_s: c.stt_s, est_cost_usd: mockCost(c, dur).total_usd, est_cost_complete: true,
    },
    cost_breakdown: mockCost(c, dur),
    latency_summary: {
      turns: turns.length, avg_turn_ms: lat.length ? lat.reduce((a, b) => a + b, 0) / lat.length : null,
      components: [
        { key: "transcriber", label: "Transcriber", avg_ms: 120 + r() * 60 }, { key: "endpointing", label: "Endpointing", avg_ms: 280 + r() * 90 },
        { key: "llm", label: "LLM", avg_ms: lat.length ? lat.reduce((a, b) => a + b, 0) / lat.length * 0.45 : null },
        { key: "voice", label: "Voice", avg_ms: 150 + r() * 60 }, { key: "transport", label: "Transport", avg_ms: null }],
    },
    steps, fields, turns, escalations, validation_failures: failures, timeline: { truncated: false, events },
  };
}

// Mock rates (not real prices): STT 0.0077/min, LLM 3 / 15 per M tokens, TTS 0.02 per 1k chars, platform 0.05/min.
function mockCost(c, dur) {
  const stt = (c.stt_s / 60) * 0.0077;
  const llm = ((c.tokens * 0.94) / 1e6) * 3 + ((c.tokens * 0.06) / 1e6) * 15;
  const tts = (c.tts_chars / 1000) * 0.02;
  const platform = (dur / 60) * 0.05;
  const total = stt + llm + tts + platform;
  const item = (key, label, usd, detail) => ({ key, label, usd, pct: (usd / total) * 100, detail });
  return { total_usd: total, complete: true, items: [
    item("stt", "STT (Speech-to-Text)", stt, { audio_s: c.stt_s }),
    item("llm", "LLM", llm, { prompt_tokens: Math.round(c.tokens * 0.94), cached_tokens: Math.round(c.tokens * 0.4), completion_tokens: Math.round(c.tokens * 0.06) }),
    item("tts", "TTS (Text-to-Speech)", tts, { characters: c.tts_chars }),
    item("platform", "Platform (LiveKit)", platform, { minutes: dur / 60 })] };
}
