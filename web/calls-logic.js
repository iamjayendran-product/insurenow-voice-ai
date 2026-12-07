// Pure helpers for the dashboard's Calls view (routing, filtering, chart geometry).
// No DOM access: unit-tested in tests/calls_logic.test.mjs.

const CALL_ID_RE = /^call_[0-9a-f]{12}$/;

export const TABS = [
  { key: "transcripts", label: "Transcripts" }, { key: "logs", label: "Logs" }, { key: "analysis", label: "Analysis" },
  { key: "structured", label: "Structured Outputs" }, { key: "messages", label: "Messages" },
  { key: "cost", label: "Call Cost" }, { key: "latency", label: "Latency Summary" },
];
const TAB_KEYS = new Set(TABS.map((t) => t.key));
export const DEFAULT_TAB = "transcripts";

/** "#/calls/call_abc.../messages" -> {view: "calls", callId, tab}; anything else is the overview.
 *  An unknown tab falls back to Transcripts, so a hand-edited URL never selects nothing. */
export function parseRoute(hash) {
  const parts = String(hash || "").replace(/^#\/?/, "").split("/").filter(Boolean);
  if (parts[0] === "calls") {
    const callId = CALL_ID_RE.test(parts[1] || "") ? parts[1] : null;
    return { view: "calls", callId, tab: callId && TAB_KEYS.has(parts[2]) ? parts[2] : DEFAULT_TAB };
  }
  return { view: "overview", callId: null, tab: DEFAULT_TAB };
}

export function routeHash(view, callId = null, tab = DEFAULT_TAB) {
  if (view === "calls") {
    if (!callId || !CALL_ID_RE.test(callId)) return "#/calls";
    return tab && tab !== DEFAULT_TAB && TAB_KEYS.has(tab) ? `#/calls/${callId}/${tab}` : `#/calls/${callId}`;
  }
  return "#/overview";
}

/** Rows for Structured Outputs: field order and status from the call detail, the caller's latest
 *  value from the content (later entries replace earlier ones); no value is null. */
export function structuredRows(detailFields, contentFields) {
  const latest = new Map();
  for (const f of Array.isArray(contentFields) ? contentFields : []) latest.set(f.field, f.value);
  return (Array.isArray(detailFields) ? detailFields : []).map((f) => ({
    field: f.field, status: f.status, value: latest.has(f.field) ? latest.get(f.field) : null,
  }));
}

export const OUTCOME_FILTERS = [
  { key: "all", label: "All" },
  { key: "completed", label: "Completed" },
  { key: "escalated", label: "Escalated" },
  { key: "abandoned", label: "Abandoned" },
  { key: "in_progress", label: "In progress" },
  { key: "flagged", label: "Needs a look" },
];

export const OUTCOME_LABELS = { completed: "Completed", escalated: "Escalated", abandoned: "Abandoned", in_progress: "In progress" };

const matches = (row, key) => (key === "all" ? true : key === "flagged" ? (row.flags || []).length > 0 : row.outcome === key);

/** Rows passing the outcome chip and the call-id search box. Order is kept. */
export function filterCalls(rows, { outcome = "all", query = "", type = "all" } = {}) {
  const q = String(query || "").trim().toLowerCase();
  return (Array.isArray(rows) ? rows : []).filter((r) => matches(r, outcome)
    && (type === "all" || r.type === type)
    && (!q || String(r.call_id || "").toLowerCase().includes(q)));
}

/** "call_0123456789ab" -> "0123...89ab", the way Vapi shortens ids; anything else is shown as is. */
export function shortCallId(id) {
  if (!id) return "—";
  const m = /^call_([0-9a-f]{4})[0-9a-f]{4}([0-9a-f]{4})$/.exec(String(id));
  return m ? `${m[1]}...${m[2]}` : String(id);
}

/** Count per filter chip, over ALL rows (so a chip never reads 0 just because another is active). */
export function countByFilter(rows) {
  const list = Array.isArray(rows) ? rows : [];
  return Object.fromEntries(OUTCOME_FILTERS.map((f) => [f.key, list.filter((r) => matches(r, f.key)).length]));
}

export const FLAG_META = {
  missed_escalation: { icon: "✕", label: "Missed escalation", short: "Missed escalation" },
  slow_turns: { icon: "!", label: "Slow replies", short: "Slow" },
  validation_failures: { icon: "!", label: "Validation failures", short: "Validation" },
  events_dropped: { icon: "!", label: "Events dropped", short: "Dropped events" },
  unfinished: { icon: "i", label: "Still running", short: "Live" },
};
export const flagMeta = (code) => FLAG_META[code] || { icon: "i", label: String(code), short: String(code) };

export const CODE_LABELS = {
  invalid_format: "Wrong format", policy_not_found: "Policy not found", policy_expired: "Policy expired",
  vehicle_mismatch: "Vehicle does not match", outside_period: "Outside policy period", future_date: "Date in the future",
  unparseable: "Not understood", blank: "Blank", unknown_field: "Unknown field", already_submitted: "Already submitted",
  invalid: "Invalid",
};
export const codeLabel = (c) => CODE_LABELS[c] || String(c);

export const FIELD_LABELS = {
  policy_number: "Policy number", vehicle_registration: "Vehicle registration", caller_name: "Caller name",
  caller_phone: "Caller phone", loss_type: "Type of loss", loss_date: "Loss date", loss_time: "Loss time",
  loss_place: "Loss place", narrative: "What happened", driver_name: "Driver name", driver_licence: "Driver licence",
  driver_is_insured: "Driver is insured", injuries: "Injuries", police_informed: "Police informed",
  fir_number: "FIR number", drivable: "Drivable", vehicle_location: "Vehicle location", garage_preference: "Garage preference",
};
export const fieldLabel = (f) => FIELD_LABELS[f] || String(f);

/** "+42.1 s" under a minute, "+1 min 05 s" above; "—" for a missing offset. */
export function fmtOffset(s) {
  if (!Number.isFinite(s)) return "—";
  if (s < 60) return `+${s.toFixed(1)} s`;
  const r = Math.round(s);
  return `+${Math.floor(r / 60)} min ${String(r % 60).padStart(2, "0")} s`;
}

/** Journey segments: widths are shares of the call's time, each at least minPct so a quick
 *  step stays visible; the result always adds up to 100. */
export function stepSegments(steps, minPct = 4) {
  const list = (Array.isArray(steps) ? steps : []).filter((s) => s && s.step);
  if (!list.length) return [];
  const total = list.reduce((a, s) => a + (Number.isFinite(s.duration_s) ? Math.max(0, s.duration_s) : 0), 0);
  let pcts = list.map((s) => (total > 0 ? (Math.max(0, s.duration_s || 0) / total) * 100 : 100 / list.length));
  pcts = pcts.map((p) => Math.max(minPct, p));
  const sum = pcts.reduce((a, b) => a + b, 0);
  return list.map((s, i) => ({ step: s.step, visit: s.visit, duration_s: s.duration_s, pct: (pcts[i] / sum) * 100 }));
}

/** {captured, total, failed} for the "x of y fields captured" line. */
export function fieldSummary(fields) {
  const list = Array.isArray(fields) ? fields : [];
  return {
    captured: list.filter((f) => f.status === "recorded").length,
    failed: list.filter((f) => f.status === "failed").length,
    total: list.length,
  };
}

const niceCeil = (v) => {
  if (!Number.isFinite(v) || v <= 0) return 1;
  const p = 10 ** Math.floor(Math.log10(v));
  for (const m of [1, 2, 2.5, 5, 10]) if (m * p >= v) return m * p;
  return 10 * p;
};

/** Geometry for the per-turn latency chart. Axis = a nice ceiling over the slowest turn and the
 *  target. Each row: total bar width, a thin breakdown (end-of-utterance, first token, first
 *  audio byte) on the same axis, and whether the turn missed the target. */
export function turnBars(turns, targetMs = 1500) {
  const list = Array.isArray(turns) ? turns : [];
  const totals = list.map((t) => t.response_latency_ms).filter(Number.isFinite);
  const axis = niceCeil(Math.max(targetMs * 1.15, ...totals));
  const pct = (ms) => (Number.isFinite(ms) && ms > 0 ? Math.min(100, (ms / axis) * 100) : 0);
  return {
    axisMs: axis,
    targetPct: pct(targetMs),
    rows: list.map((t) => ({
      index: t.index, offset_s: t.offset_s, total: Number.isFinite(t.response_latency_ms) ? t.response_latency_ms : null,
      totalPct: pct(t.response_latency_ms), slow: Number.isFinite(t.response_latency_ms) && t.response_latency_ms > targetMs,
      interrupted: !!t.interrupted, source: t.latency_source || null,
      parts: [
        { key: "eou", label: "End of speech", ms: t.eou_delay_ms, pct: pct(t.eou_delay_ms) },
        { key: "llm", label: "First token", ms: t.llm_ttft_ms, pct: pct(t.llm_ttft_ms) },
        { key: "tts", label: "First audio", ms: t.tts_ttfb_ms, pct: pct(t.tts_ttfb_ms) },
      ].filter((p) => Number.isFinite(p.ms)),
    })),
  };
}

export const EVENT_GROUPS = [
  { key: "all", label: "All" }, { key: "flow", label: "Steps and fields" }, { key: "turns", label: "Turns and usage" },
  { key: "safety", label: "Safety and escalation" },
];
const GROUP_OF = {
  call_started: "flow", call_ended: "flow", step_entered: "flow", field_recorded: "flow", correction: "flow",
  claim_submitted: "flow", validation_failed: "safety", escalated: "safety", callback_requested: "safety",
  danger_signal: "safety", turn_metrics: "turns", llm_usage: "turns",
};
export const eventGroup = (type) => GROUP_OF[type] || "flow";
export const filterEvents = (events, group) => (Array.isArray(events) ? events : [])
  .filter((e) => group === "all" || eventGroup(e.type) === group);

/** Donut geometry: each component with a known cost, as a share of the known total, cumulative
 *  from 0 to 1 (so the caller can turn start/end into arc angles). No known cost: nothing to draw. */
export function donutSegments(items) {
  const known = (Array.isArray(items) ? items : []).filter((i) => Number.isFinite(i.usd) && i.usd > 0);
  const total = known.reduce((a, i) => a + i.usd, 0);
  if (!(total > 0)) return [];
  let at = 0;
  return known.map((i) => {
    const share = i.usd / total;
    const seg = { key: i.key, pct: share * 100, start: at, end: at + share };
    at += share;
    return seg;
  });
}
