import assert from "node:assert/strict";
import {
  OUTCOME_FILTERS, codeLabel, countByFilter, eventGroup, fieldSummary, filterCalls, filterEvents, flagMeta, fmtOffset,
  parseRoute, routeHash, stepSegments, turnBars, TABS, structuredRows, donutSegments, shortCallId,
} from "../web/calls-logic.js";
import { mockAssistant, mockBundle, mockContent, mockDetail } from "../web/dashboard-mock.js";

// routing: only a well-formed call id selects a call; anything else falls back safely
const ID = "call_0123456789ab";
assert.deepEqual(parseRoute(`#/calls/${ID}`), { view: "calls", callId: ID, tab: "transcripts" });
assert.deepEqual(parseRoute("#/calls"), { view: "calls", callId: null, tab: "transcripts" });
assert.deepEqual(parseRoute("#/calls/call_XYZ"), { view: "calls", callId: null, tab: "transcripts" });
assert.deepEqual(parseRoute("#/calls/<script>"), { view: "calls", callId: null, tab: "transcripts" });
assert.deepEqual(parseRoute(""), { view: "overview", callId: null, tab: "transcripts" });
assert.deepEqual(parseRoute("#/overview"), { view: "overview", callId: null, tab: "transcripts" });
assert.deepEqual(parseRoute("#/nonsense/x"), { view: "overview", callId: null, tab: "transcripts" });

// Vapi-style list: short ids ("0123...89ab"), and a Call Types filter
assert.equal(shortCallId("call_0123456789ab"), "0123...89ab");
assert.equal(shortCallId("weird"), "weird");
assert.equal(shortCallId(null), "—");
const typed = [{ call_id: "call_000000000001", outcome: "completed", type: "Web" }, { call_id: "call_000000000002", outcome: "completed", type: "Phone" }];
assert.equal(filterCalls(typed, { type: "all" }).length, 2);
assert.deepEqual(filterCalls(typed, { type: "Web" }).map((r) => r.call_id), ["call_000000000001"]);
assert.equal(filterCalls(typed, { type: "Web", query: "0002" }).length, 0);

// tabs: fixed order, in the URL so a refresh keeps the selected tab; unknown tabs fall back
assert.deepEqual(TABS.map((t) => t.key), ["transcripts", "logs", "analysis", "structured", "messages", "cost", "latency"]);
assert.deepEqual(TABS.map((t) => t.label), ["Transcripts", "Logs", "Analysis", "Structured Outputs", "Messages", "Call Cost", "Latency Summary"]);
assert.equal(parseRoute(`#/calls/${ID}/messages`).tab, "messages");
assert.equal(parseRoute(`#/calls/${ID}/latency`).tab, "latency");
assert.equal(parseRoute(`#/calls/${ID}/<img>`).tab, "transcripts");
assert.equal(routeHash("calls", ID, "cost"), `#/calls/${ID}/cost`);
assert.equal(routeHash("calls", ID, "transcripts"), `#/calls/${ID}`);
assert.equal(routeHash("calls", ID, "nope"), `#/calls/${ID}`);

// structured outputs: field order from the detail, latest recorded value wins, missing = no value
const sr = structuredRows(
  [{ field: "caller_name", status: "recorded" }, { field: "caller_phone", status: "failed" }, { field: "loss_date", status: "not_captured" }],
  [{ field: "caller_name", value: "Raj" }, { field: "caller_name", value: "Rajesh" }, { field: "caller_phone", value: "98" }]);
assert.deepEqual(sr.map((r) => [r.field, r.value, r.status]),
  [["caller_name", "Rajesh", "recorded"], ["caller_phone", "98", "failed"], ["loss_date", null, "not_captured"]]);
assert.deepEqual(structuredRows([], null), []);
assert.equal(routeHash("calls", ID), `#/calls/${ID}`);
assert.equal(routeHash("calls", "bad"), "#/calls");
assert.equal(routeHash("overview"), "#/overview");

// filters and counts
const rows = [
  { call_id: "call_000000000001", outcome: "completed", flags: [] },
  { call_id: "call_000000000002", outcome: "escalated", flags: ["slow_turns"] },
  { call_id: "call_00000000000a", outcome: "abandoned", flags: ["missed_escalation", "validation_failures"] },
  { call_id: "call_000000000004", outcome: "in_progress", flags: ["unfinished"] },
];
assert.equal(filterCalls(rows).length, 4);
assert.deepEqual(filterCalls(rows, { outcome: "escalated" }).map((r) => r.call_id), ["call_000000000002"]);
assert.equal(filterCalls(rows, { outcome: "flagged" }).length, 3);
assert.deepEqual(filterCalls(rows, { query: " 00000A " }).map((r) => r.call_id), ["call_00000000000a"]);  // trimmed, case-insensitive
assert.deepEqual(filterCalls(rows, { outcome: "completed", query: "0002" }), []);                          // both apply
assert.deepEqual(filterCalls(null), []);
const counts = countByFilter(rows);
assert.deepEqual(counts, { all: 4, completed: 1, escalated: 1, abandoned: 1, in_progress: 1, flagged: 3 });
assert.deepEqual(OUTCOME_FILTERS.map((f) => f.key), Object.keys(counts));

// flags are never colour alone: every code has an icon and a label
for (const code of ["missed_escalation", "slow_turns", "validation_failures", "events_dropped", "unfinished", "something_new"]) {
  const m = flagMeta(code);
  assert.ok(m.icon && m.label && m.short, code);
}
assert.equal(codeLabel("policy_expired"), "Policy expired");
assert.equal(codeLabel("brand_new_code"), "brand_new_code");

// offsets
assert.equal(fmtOffset(0), "+0.0 s");
assert.equal(fmtOffset(42.14), "+42.1 s");
assert.equal(fmtOffset(65), "+1 min 05 s");
assert.equal(fmtOffset(null), "—");

// journey: segments add up to 100, quick steps stay visible, repeat visits are kept
const segs = stepSegments([
  { step: "CONSENT", visit: 1, duration_s: 0.2 }, { step: "SAFETY", visit: 1, duration_s: 50 },
  { step: "POLICY", visit: 1, duration_s: 50 }, { step: "SAFETY", visit: 2, duration_s: 0 },
]);
assert.equal(segs.length, 4);
assert.ok(Math.abs(segs.reduce((a, s) => a + s.pct, 0) - 100) < 1e-9);
assert.ok(segs.every((s) => s.pct >= 3), "minimum width keeps tiny steps visible");
assert.equal(segs[3].visit, 2);
assert.deepEqual(stepSegments([]), []);
assert.ok(Math.abs(stepSegments([{ step: "A", duration_s: 0 }, { step: "B", duration_s: 0 }])[0].pct - 50) < 1e-9);

// fields
assert.deepEqual(fieldSummary([{ status: "recorded" }, { status: "failed" }, { status: "not_captured" }, { status: "recorded" }]),
  { captured: 2, failed: 1, total: 4 });

// latency chart: shared axis, target mark, slow turns flagged, missing parts skipped
const bars = turnBars([
  { index: 1, offset_s: 5, response_latency_ms: 900, eou_delay_ms: 300, llm_ttft_ms: 400, tts_ttfb_ms: 150, latency_source: "e2e" },
  { index: 2, offset_s: 9, response_latency_ms: 2100, latency_source: "components" },
  { index: 3, offset_s: 12, response_latency_ms: null },
], 1500);
assert.equal(bars.axisMs, 2500);
assert.ok(bars.targetPct > 0 && bars.targetPct < 100);
assert.deepEqual(bars.rows.map((r) => r.slow), [false, true, false]);
assert.equal(bars.rows[0].parts.length, 3);
assert.equal(bars.rows[1].parts.length, 0);
assert.equal(bars.rows[2].total, null);
assert.equal(bars.rows[2].totalPct, 0);
assert.ok(bars.rows.every((r) => r.totalPct <= 100));
assert.equal(turnBars([], 1500).rows.length, 0);

// events
assert.equal(eventGroup("escalated"), "safety");
assert.equal(eventGroup("turn_metrics"), "turns");
assert.equal(eventGroup("field_recorded"), "flow");
assert.equal(eventGroup("unheard_of"), "flow");
const evs = [{ type: "step_entered" }, { type: "turn_metrics" }, { type: "escalated" }];
assert.equal(filterEvents(evs, "all").length, 3);
assert.deepEqual(filterEvents(evs, "safety").map((e) => e.type), ["escalated"]);

// mock detail has the same shape the renderer reads, for every mock call
const now = Date.UTC(2026, 10, 10, 12);
for (const variant of ["1", "fail"]) {
  const bundle = mockBundle(variant, "24h", now);
  for (const row of bundle.calls) {
    const d = mockDetail(row.call_id, variant, now);
    for (const key of ["steps", "fields", "turns", "flags", "escalations", "validation_failures"]) assert.ok(Array.isArray(d[key]), key);
    assert.ok(d.timeline && Array.isArray(d.timeline.events) && d.stats && d.fields.length >= 16);
    assert.deepEqual(d.flags.map((f) => f.code).sort(), [...row.flags].sort(), "list flags match detail flags");
    assert.equal(d.outcome, row.outcome);
    const segsFor = stepSegments(d.steps);
    assert.ok(Math.abs(segsFor.reduce((a, s) => a + s.pct, 0) - 100) < 1e-6);
  }
}
assert.throws(() => mockDetail("call_ffffffffffff", "1", now));

// donut: shares of the known cost, cumulative from 0 to 1; nothing to draw without a known cost
const seg = donutSegments([{ key: "stt", usd: 0.01 }, { key: "llm", usd: null }, { key: "tts", usd: 0.03 }, { key: "platform", usd: 0.06 }]);
assert.deepEqual(seg.map((x) => x.key), ["stt", "tts", "platform"]);
assert.ok(Math.abs(seg[0].pct - 10) < 1e-9 && Math.abs(seg[2].pct - 60) < 1e-9);
assert.equal(seg[0].start, 0);
assert.ok(seg.every((x, i) => i === 0 || Math.abs(x.start - seg[i - 1].end) < 1e-9));
assert.ok(Math.abs(seg.at(-1).end - 1) < 1e-9);
assert.deepEqual(donutSegments([{ key: "stt", usd: null }]), []);
assert.deepEqual(donutSegments([{ key: "stt", usd: 0 }]), []);
assert.deepEqual(donutSegments(undefined), []);
for (const variant of ["1", "fail"]) {
  const row = mockBundle(variant, "24h", now).calls[0];
  assert.ok(["completed", "escalated", "abandoned", "in_progress"].includes(row.ended_reason) && row.type === "Web" && row.model, "list row has Vapi columns");
  const a = mockAssistant(variant, now);
  assert.equal(a.name, "David");
  assert.ok(a.transcriber.provider && a.model.model && a.voice.provider);
  const d = mockDetail(row.call_id, variant, now);
  assert.deepEqual(d.cost_breakdown.items.map((i) => i.key), ["stt", "llm", "tts", "platform"]);
  assert.deepEqual(d.latency_summary.components.map((c) => c.key), ["transcriber", "endpointing", "llm", "voice", "transport"]);
  assert.equal(d.latency_summary.components.at(-1).avg_ms, null);
}

// mock content: same shape as /content, and it carries text a renderer must show literally
const mc = mockContent(mockBundle("1", "24h", now).calls[0].call_id, "1", now);
assert.ok(mc.recorded && mc.messages.length >= 4 && Array.isArray(mc.fields));
assert.ok(mc.messages.every((m) => ["user", "assistant", "tool"].includes(m.role) && typeof m.text === "string"));
assert.ok(mc.messages.some((m) => m.text.includes("<b>")), "mock includes markup that must render as text");
console.log("ok");
