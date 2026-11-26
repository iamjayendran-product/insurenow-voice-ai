// DOM rendering for the dashboard's Calls view: the call list and one call's detail.
// Built with createElement / textContent only (no HTML strings). Values of claim fields
// are never in the data, so none can be shown: only field names, statuses and codes.
import {
  EMERGENCY_REASONS, LATENCY_TARGET_MS, REASON_LABELS, STAGE_LABELS, el, fmtDuration, fmtMs, fmtNum, fmtUsd, relTime,
} from "./dashboard-render.js";
import {
  EVENT_GROUPS, OUTCOME_LABELS, codeLabel, fieldLabel, fieldSummary, filterEvents, flagMeta, fmtOffset, stepSegments,
  turnBars,
} from "./calls-logic.js";

const stage = (s) => STAGE_LABELS[s] || s || "—";
const clock = (iso) => {
  const d = new Date(iso);
  return Number.isFinite(d.getTime()) ? d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit" }) : "—";
};
const dayTime = (iso) => {
  const d = new Date(iso);
  return Number.isFinite(d.getTime()) ? d.toLocaleString([], { day: "2-digit", month: "short", hour: "2-digit", minute: "2-digit" }) : "—";
};

export function outcomePill(outcome) {
  return el("span", { class: `opill opill-${outcome}`, text: OUTCOME_LABELS[outcome] || outcome || "—" });
}

function flagChip(code) {
  const m = flagMeta(code);
  return el("span", { class: `flag-chip flag-${code}`, title: m.label },
    el("span", { "aria-hidden": "true", text: `${m.icon} ` }), el("span", { text: m.short }));
}

// ---- list -------------------------------------------------------------------------------

/** One row per call as a link to #/calls/<id>. `selectedId` is marked aria-current. */
export function renderCallsList(root, rows, { selectedId = null, nowMs = Date.now(), emptyText = "No calls match" } = {}) {
  root.replaceChildren();
  if (!rows.length) { root.append(el("li", { class: "empty", text: emptyText })); return; }
  for (const r of rows) {
    const bits = [fmtDuration(r.duration_s), `reached ${stage(r.furthest_step)}`, `${fmtNum(r.turns)} turn${r.turns === 1 ? "" : "s"}`];
    const reason = r.escalation_reason;
    const a = el("a", {
      class: "call-row", href: `#/calls/${r.call_id}`, "aria-current": r.call_id === selectedId ? "true" : null,
    },
    el("span", { class: "call-row-top" },
      el("strong", { class: "call-time", text: clock(r.started_at) }),
      el("span", { class: "muted", text: relTime(r.started_at, nowMs) }),
      outcomePill(r.outcome)),
    el("span", { class: "call-row-meta", text: bits.join(" · ") }),
    reason ? el("span", { class: "call-row-reason", text: `${EMERGENCY_REASONS.has(reason) ? "⚠ " : ""}${REASON_LABELS[reason] || reason}` }) : null,
    (r.flags || []).length ? el("span", { class: "call-row-flags" }, (r.flags || []).map(flagChip)) : null);
    root.append(el("li", {}, a));
  }
}

// ---- detail -----------------------------------------------------------------------------

const section = (title, ...body) => el("section", { class: "cd-section" }, el("h3", { text: title }), ...body);
const note = (text) => el("p", { class: "note", text });

function tile(label, value, sub) {
  return el("div", { class: "tile" }, el("p", { class: "tile-label", text: label }), el("p", { class: "tile-value", text: value }),
    sub ? el("p", { class: "tile-note", text: sub }) : null);
}

function table(caption, headers, rows) {
  const t = el("table", { class: "data-table" }, el("caption", { class: "sr-only", text: caption }));
  t.append(el("thead", {}, el("tr", {}, headers.map((h) => el("th", { scope: "col", text: h })))));
  t.append(el("tbody", {}, rows.map((r) => el("tr", {}, r.map((c) => el("td", {}, c))))));
  return el("div", { class: "table-wrap" }, t);
}

function header(d) {
  const ref = d.claim_reference ? `Claim ${d.claim_reference}` : d.callback_id ? `Callback ${d.callback_id}` : null;
  const meta = [
    ["Started", `${dayTime(d.started_at)} (${relTime(d.started_at)})`],
    ["Duration", d.ended_at ? fmtDuration(d.duration_s) : `${fmtDuration(d.duration_s)} so far`],
    ["Reached", stage(d.furthest_step)],
    ["Model", d.model || "—"],
    ref ? ["Result", ref] : null,
    d.escalation_reason ? ["Escalation", `${EMERGENCY_REASONS.has(d.escalation_reason) ? "⚠ " : ""}${REASON_LABELS[d.escalation_reason] || d.escalation_reason}`] : null,
  ].filter(Boolean);
  return el("header", { class: "cd-head" },
    el("a", { class: "back-btn", href: "#/calls", text: "← All calls" }),
    el("div", { class: "cd-title" }, el("h2", { text: "Call details" }), outcomePill(d.outcome)),
    el("p", { class: "cd-id muted", text: d.call_id }),
    el("dl", { class: "cd-meta" }, meta.map(([k, v]) => el("div", {}, el("dt", { text: k }), el("dd", { text: v })))));
}

function flags(d) {
  if (!d.flags.length) return el("p", { class: "cd-clear", text: "✓ Nothing needs attention on this call." });
  return el("ul", { class: "cd-flags" }, d.flags.map((f) => {
    const m = flagMeta(f.code);
    return el("li", { class: `flag flag-${f.level}` }, el("span", { class: "flag-icon", "aria-hidden": "true", text: m.icon }),
      el("span", {}, el("strong", { text: `${m.label}. ` }), f.message));
  }));
}

function tiles(d) {
  const s = d.stats;
  return el("div", { class: "tiles cd-tiles" },
    tile("Turns", fmtNum(s.turns), `${fmtNum(s.corrections)} correction${s.corrections === 1 ? "" : "s"}`),
    tile("Median reply", fmtMs(s.latency_p50_ms), `target ≤ ${fmtNum(LATENCY_TARGET_MS)} ms`),
    tile("Slowest reply", fmtMs(s.latency_max_ms), s.slow_turns ? `${fmtNum(s.slow_turns)} over target` : "none over target"),
    tile("Validation failures", fmtNum(s.validation_failures), s.validation_failures ? "see the table below" : "none"),
    tile("Est. cost", fmtUsd(s.est_cost_usd), s.est_cost_complete ? "all rates set" : "partial: LLM rates unset"));
}

function journey(d) {
  const segs = stepSegments(d.steps);
  if (!segs.length) return section("Journey", el("p", { class: "empty", text: "No steps recorded" }));
  const bar = el("div", { class: "journey", role: "img", "aria-label": `Time spent per step: ${segs.map((s) => `${stage(s.step)} ${fmtDuration(s.duration_s)}`).join(", ")}` });
  segs.forEach((s, i) => {
    const seg = el("span", { class: `journey-seg js-${i % 3}`, title: `${stage(s.step)}${s.visit > 1 ? ` (visit ${s.visit})` : ""}: ${fmtDuration(s.duration_s)}`,
      text: s.pct >= 9 ? stage(s.step) : "" });
    seg.style.width = `${s.pct}%`;
    bar.append(seg);
  });
  const rows = d.steps.map((s) => [stage(s.step) + (s.visit > 1 ? ` (visit ${s.visit})` : ""), fmtOffset(s.entered_s), fmtDuration(s.duration_s)]);
  return section("Journey", note("How long the call spent in each step. A step shows again if the caller went back to it."), bar,
    el("details", { class: "table-view" }, el("summary", { text: "Show step times" }), table("Steps with time spent", ["Step", "Entered", "Time in step"], rows)));
}

const STATUS_VIEW = {
  recorded: { icon: "✓", text: "Captured" },
  failed: { icon: "✕", text: "Failed" },
  not_captured: { icon: "–", text: "Not captured" },
};

function fields(d) {
  const sum = fieldSummary(d.fields);
  const rows = d.fields.map((f) => {
    const v = STATUS_VIEW[f.status] || STATUS_VIEW.not_captured;
    return [fieldLabel(f.field),
      el("span", { class: `fs fs-${f.status}` }, el("span", { "aria-hidden": "true", text: `${v.icon} ` }), v.text),
      fmtNum(f.recorded + f.failures),
      f.failure_codes.length ? f.failure_codes.map(codeLabel).join(", ") : "—",
      fmtNum(f.corrections), f.first_s === null ? "—" : fmtOffset(f.first_s)];
  });
  return section("Fields",
    note(`${sum.captured} of ${sum.total} captured${sum.failed ? `, ${sum.failed} failed` : ""}. Only the field name and status are stored: the values the caller gave are never shown here.`),
    table("Claim fields captured on this call", ["Field", "Status", "Attempts", "Problems", "Corrections", "First captured"], rows));
}

function latency(d) {
  const bars = turnBars(d.turns, LATENCY_TARGET_MS);
  if (!bars.rows.length) return section("Response time per turn", el("p", { class: "empty", text: "No spoken turns recorded" }));
  const list = el("ol", { class: "turn-rows" });
  for (const r of bars.rows) {
    const bar = el("span", { class: "turn-bar", role: "img",
      "aria-label": `Turn ${r.index}: ${r.total === null ? "no latency recorded" : fmtMs(r.total)}${r.slow ? ", over target" : ""}` });
    const fill = el("span", { class: `turn-fill${r.slow ? " turn-slow" : ""}` });
    fill.style.width = `${r.totalPct}%`;
    const mark = el("span", { class: "target-mark", "aria-hidden": "true" });
    mark.style.left = `${bars.targetPct}%`;
    bar.append(fill, mark);
    const sub = el("span", { class: "turn-sub", "aria-hidden": "true" });
    r.parts.forEach((p, i) => {
      const seg = el("span", { class: `turn-part tp-${i}`, title: `${p.label}: ${fmtMs(p.ms)}` });
      seg.style.width = `${p.pct}%`;
      sub.append(seg);
    });
    list.append(el("li", { class: "turn-row" },
      el("span", { class: "turn-label" }, el("strong", { text: `Turn ${r.index}` }), el("span", { class: "muted", text: ` ${fmtOffset(r.offset_s)}` })),
      el("span", { class: "turn-chart" }, bar, r.parts.length ? sub : null),
      el("span", { class: "turn-val" }, r.slow ? el("span", { class: "tag-emerg", "aria-hidden": "true", text: "! " }) : null,
        r.total === null ? "—" : fmtMs(r.total), r.interrupted ? el("span", { class: "muted", text: " interrupted" }) : null)));
  }
  const rows = bars.rows.map((r) => [`Turn ${r.index}`, fmtOffset(r.offset_s), r.total === null ? "—" : fmtMs(r.total),
    ...["eou", "llm", "tts"].map((k) => { const p = r.parts.find((x) => x.key === k); return p ? fmtMs(p.ms) : "—"; }),
    r.source === "e2e" ? "measured" : r.source === "components" ? "estimated" : "—"]);
  return section("Response time per turn",
    note(`Time from the caller finishing to David starting to speak. The dotted line is the ${fmtNum(LATENCY_TARGET_MS)} ms target; the thin bar below each turn splits it into end-of-speech wait, first token and first audio (these can overlap, so they may not add up).`),
    list,
    el("details", { class: "table-view" }, el("summary", { text: "Show data table" }),
      table("Per-turn latency", ["Turn", "When", "Total", "End of speech", "First token", "First audio", "Source"], rows)));
}

function safety(d) {
  const esc = d.escalations.map((e) => el("li", {},
    el("span", { class: "t", text: fmtOffset(e.offset_s) }), " ",
    el("strong", { text: `${EMERGENCY_REASONS.has(e.reason) ? "⚠ " : ""}${REASON_LABELS[e.reason] || e.reason || "Escalated"}` }),
    e.upgraded ? ` (raised from ${REASON_LABELS[e.previous_reason] || e.previous_reason || "an earlier reason"})` : ` during ${stage(e.from_step)}`));
  const fails = d.validation_failures;
  return section("Safety and validation",
    el("h4", { text: "Escalations" }),
    esc.length ? el("ul", { class: "plain-list" }, esc) : el("p", { class: "empty", text: "None: the call was not escalated." }),
    d.stats.danger_signals ? note(`${d.stats.danger_signals} injury or danger signal${d.stats.danger_signals === 1 ? "" : "s"} heard on this call.`) : null,
    el("h4", { text: "Validation failures" }),
    fails.length
      ? table("Validation failures", ["When", "Field", "Problem", "Attempt"],
        fails.map((f) => [fmtOffset(f.offset_s), f.field ? fieldLabel(f.field) : "—", codeLabel(f.reason_code), f.attempt ? `#${f.attempt}` : "—"]))
      : el("p", { class: "empty", text: "None." }));
}

function usage(d) {
  const s = d.stats;
  const cell = (label, value) => el("div", { class: "stat" }, el("h3", { text: label }), el("p", { class: "stat-value", text: value }));
  return section("Usage",
    el("div", { class: "stats compact" },
      cell("Prompt tokens", fmtNum(s.prompt_tokens)), cell("Completion tokens", fmtNum(s.completion_tokens)),
      cell("Cached tokens", fmtNum(s.cached_tokens)), cell("Model requests", fmtNum(s.llm_requests)),
      cell("Speech heard", s.stt_audio_s ? `${fmtNum(s.stt_audio_s, 0)} s` : "—"), cell("Speech spoken", s.tts_chars ? `${fmtNum(s.tts_chars)} chars` : "—")));
}

function eventLine(e) {
  const bits = Object.entries(e.data || {}).map(([k, v]) => `${k}=${v === null ? "—" : String(v)}`);
  return el("li", {}, el("span", { class: "t", text: fmtOffset(e.t_offset_s) }), " ",
    el("strong", { text: e.type.replace(/_/g, " ") }),
    e.step ? ` [${stage(e.step)}]` : "", e.field ? ` ${fieldLabel(e.field)}` : "",
    bits.length ? el("span", { class: "muted", text: ` ${bits.join(", ")}` }) : null);
}

function eventLog(d) {
  const events = d.timeline.events;
  const list = el("ol", { class: "timeline" });
  const select = el("select", { id: "event-group", "aria-label": "Filter events" },
    EVENT_GROUPS.map((g) => el("option", { value: g.key, text: g.label })));
  const draw = () => {
    const shown = filterEvents(events, select.value);
    list.replaceChildren(...(shown.length ? shown.map(eventLine) : [el("li", { class: "empty", text: "No events in this group" })]));
  };
  select.addEventListener("change", draw);
  draw();
  return section("Event log",
    el("div", { class: "cd-log-tools" }, el("label", { for: "event-group", text: "Show" }), select,
      el("span", { class: "muted", text: `${events.length} of ${d.events_total} events${d.timeline.truncated ? " (truncated)" : ""}` })),
    el("div", { class: "table-wrap" }, list));
}

/** Full detail for one call payload (GET /metrics/calls/{id}). */
export function renderCallDetail(root, d) {
  root.replaceChildren(header(d), flags(d), tiles(d), journey(d), fields(d), latency(d), safety(d), usage(d), eventLog(d));
}

export function renderCallMessage(root, text, { error = false } = {}) {
  root.replaceChildren(el("p", { class: error ? "error" : "empty", text }));
}
