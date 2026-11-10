// Monitoring dashboard rendering, shared by the live path (dashboard.js) and the
// mock path (dashboard-mock.js). Everything goes into the DOM through
// createElement / createElementNS / textContent: no HTML strings anywhere.
// The pure helpers at the top have no DOM access (node unit-tested).

// ---- pure helpers ---------------------------------------------------------------

export const STAGE_LABELS = {
  CONSENT: "Consent", SAFETY: "Safety", POLICY: "Policy", LOSS: "Loss", NARRATIVE: "Narrative",
  POLICE: "Police", VEHICLE: "Vehicle", CONFIRM: "Confirm", DONE: "Done", ESCALATED: "Escalated",
};
export const REASON_LABELS = {
  injury: "Injury", danger: "Danger", distressed: "Distressed caller", caller_request: "Human requested",
  validation: "Validation failures", out_of_scope: "Out of scope", coverage_question: "Coverage question",
  other: "Other",
};
export const REASON_ORDER = ["danger", "injury", "distressed", "caller_request", "validation",
  "out_of_scope", "coverage_question", "other"];
export const EMERGENCY_REASONS = new Set(["injury", "danger"]);
export const LATENCY_TARGET_MS = 1500;

const BADGES = {
  pass: { cls: "badge-pass", icon: "✓", text: "Pass" },
  fail: { cls: "badge-fail", icon: "✕", text: "Fail" },
  no_data: { cls: "badge-nodata", icon: "–", text: "No data" },
  none: { cls: "badge-nodata", icon: "–", text: "No target" },
  warn: { cls: "badge-warn", icon: "!", text: "Not a release" },
};

/** Badge for a target status. Unknown statuses are neutral, never green. */
export function badgeFor(status) {
  return { ...(BADGES[status] || BADGES.no_data) };
}

/** Badge for an eval verdict: ONLY "release" is a pass. */
export function verdictBadge(verdict) {
  if (verdict === "release") return { ...BADGES.pass, text: "Release" };
  if (verdict === "failed") return { ...BADGES.fail, text: "Failed" };
  if (verdict === "partial") return { ...BADGES.warn, text: "Partial" };
  if (verdict === "stale") return { ...BADGES.warn, text: "Stale" };
  return { ...BADGES.no_data };
}

/** Hard-gate badge: true pass, false fail, anything else no data. */
export const gateBadge = (ok) => badgeFor(ok === true ? "pass" : ok === false ? "fail" : "no_data");

/** Bar length for value on a 0..max scale over `width` px; >0 values get at least 2 px. */
export function barWidth(value, max, width) {
  const v = Number(value), mx = Number(max);
  if (!Number.isFinite(v) || !Number.isFinite(mx) || v <= 0 || mx <= 0 || width <= 0) return 0;
  return Math.max(2, Math.min(width, (v / mx) * width));
}

/** A "nice" axis ceiling >= value (1, 2, 2.5, 5 x 10^n). */
export function niceMax(value) {
  const v = Number(value);
  if (!Number.isFinite(v) || v <= 0) return 1;
  const p = 10 ** Math.floor(Math.log10(v));
  for (const m of [1, 2, 2.5, 5, 10]) if (m * p >= v) return m * p;
  return 10 * p;
}

export function linearScale(d0, d1, r0, r1) {
  const span = d1 - d0 || 1;
  return (v) => r0 + ((v - d0) / span) * (r1 - r0);
}

/** "just now", "5 min ago", "3 h ago", "2 d ago" (nowMs injectable for tests). */
export function relTime(iso, nowMs = Date.now()) {
  const t = Date.parse(iso);
  if (!Number.isFinite(t)) return "—";
  const s = Math.max(0, Math.round((nowMs - t) / 1000));
  if (s < 45) return "just now";
  if (s < 3600) return `${Math.max(1, Math.round(s / 60))} min ago`;
  if (s < 86400) return `${Math.round(s / 3600)} h ago`;
  return `${Math.round(s / 86400)} d ago`;
}

export function fmtPct(v, digits = 0) {
  return Number.isFinite(v) ? `${(v * 100).toFixed(digits)}%` : "—";
}
export function fmtMs(v) {
  return Number.isFinite(v) ? `${Math.round(v).toLocaleString("en-IN")} ms` : "—";
}
export function fmtDuration(s) {
  if (!Number.isFinite(s)) return "—";
  const r = Math.round(s);
  return r < 60 ? `${r} s` : `${Math.floor(r / 60)} min ${String(r % 60).padStart(2, "0")} s`;
}
export function fmtUsd(v, digits = 4) {
  return Number.isFinite(v) ? `$${v.toFixed(digits)}` : "—";
}
export function fmtNum(v, digits = 0) {
  return Number.isFinite(v) ? v.toLocaleString("en-IN", { maximumFractionDigits: digits }) : "—";
}

/** Map baseline eval runs (oldest first) to chart points; only "release" is marked pass. */
export function trendPoints(trend, width, height, pad = { l: 40, r: 16, t: 12, b: 24 }) {
  const runs = Array.isArray(trend) ? trend : [];
  const n = runs.length;
  const x = (i) => (n <= 1 ? pad.l + (width - pad.l - pad.r) / 2
    : pad.l + (i * (width - pad.l - pad.r)) / (n - 1));
  const y = linearScale(0, 1, height - pad.b, pad.t);
  return runs.map((r, i) => ({
    id: r.id, x: x(i),
    yPass: y(clamp01(r.pass_rate)),
    yAcc: Number.isFinite(r.field_accuracy) ? y(clamp01(r.field_accuracy)) : null,
    verdict: r.verdict,
    pass: r.verdict === "release",
    run: r,
  }));
}
const clamp01 = (v) => (Number.isFinite(v) ? Math.min(1, Math.max(0, v)) : 0);

/** Meter state for used/limit: fraction (0..1+), and severity. */
export function meterState(used, limit) {
  const f = Number.isFinite(used) && Number.isFinite(limit) && limit > 0 ? used / limit : null;
  const level = f === null ? "unknown" : f >= 1 ? "critical" : f >= 0.8 ? "warning" : "ok";
  return { fraction: f, level };
}

/** Tile status for a KPI against the summary's target results. */
export function tileStatus(key, summary) {
  const t = summary && summary.targets ? summary.targets[key] : null;
  if (t && t.status) return t.status;
  if (summary && summary.kpis && summary.kpis.calls === 0) return "no_data";
  return "none";
}

// ---- DOM helpers -------------------------------------------------------------------

const SVGNS = "http://www.w3.org/2000/svg";

export function el(tag, attrs = {}, ...children) {
  const node = document.createElement(tag);
  setAttrs(node, attrs);
  for (const c of children.flat()) if (c !== null && c !== undefined && c !== false)
    node.append(typeof c === "string" ? document.createTextNode(c) : c);
  return node;
}

function sv(tag, attrs = {}, ...children) {
  const node = document.createElementNS(SVGNS, tag);
  for (const [k, v] of Object.entries(attrs)) if (v !== null && v !== undefined) node.setAttribute(k, String(v));
  for (const c of children.flat()) if (c) node.append(typeof c === "string" ? document.createTextNode(c) : c);
  return node;
}

function setAttrs(node, attrs) {
  for (const [k, v] of Object.entries(attrs)) {
    if (v === null || v === undefined || v === false) continue;
    if (k === "text") node.textContent = String(v);
    else if (k === "class") node.className = v;
    else node.setAttribute(k, v === true ? "" : String(v));
  }
}

export function badge(status, override) {
  const b = override || badgeFor(status);
  return el("span", { class: `badge ${b.cls}` },
    el("span", { class: "badge-icon", "aria-hidden": "true", text: b.icon }), el("span", { text: b.text }));
}

function empty(text) {
  return el("p", { class: "empty", text });
}

function dataTable(caption, headers, rows) {
  const t = el("table", { class: "data-table" }, el("caption", { class: "sr-only", text: caption }));
  t.append(el("thead", {}, el("tr", {}, headers.map((h) => el("th", { scope: "col", text: h })))));
  t.append(el("tbody", {}, rows.map((r) => el("tr", {}, r.map((c) => el("td", { text: c }))))));
  return el("details", { class: "table-view" }, el("summary", { text: "Show data table" }),
    el("div", { class: "table-wrap" }, t));
}

function legend(items) {
  return el("ul", { class: "legend", "aria-label": "Legend" }, items.map(([cls, label, kind]) =>
    el("li", {}, el("span", { class: `key ${kind || "key-line"} ${cls}`, "aria-hidden": "true" }), label)));
}

// Shared hover tooltip (enhances; every value is also in a table view).
let tipNode = null;
function tip() {
  if (!tipNode) {
    tipNode = document.getElementById("viz-tip") || el("div", { id: "viz-tip", class: "viz-tip", role: "presentation" });
    if (!tipNode.isConnected) document.body.append(tipNode);
    tipNode.hidden = true;
  }
  return tipNode;
}
function showTip(evt, lines) {
  const t = tip();
  t.replaceChildren(...lines.map(([value, label]) =>
    el("div", { class: "tip-row" }, el("strong", { text: value }), label ? el("span", { text: ` ${label}` }) : null)));
  t.hidden = false;
  const r = evt.target.getBoundingClientRect ? evt.target.getBoundingClientRect() : null;
  const x = evt.clientX ?? (r ? r.left + r.width / 2 : 0);
  const y = evt.clientY ?? (r ? r.top : 0);
  t.style.left = `${Math.min(window.innerWidth - 220, x + 12) + window.scrollX}px`;
  t.style.top = `${y + 12 + window.scrollY}px`;
}
function hideTip() { if (tipNode) tipNode.hidden = true; }

function hoverable(node, lines) {
  node.setAttribute("tabindex", "0");
  node.addEventListener("pointermove", (e) => showTip(e, lines));
  node.addEventListener("pointerleave", hideTip);
  node.addEventListener("focus", (e) => showTip(e, lines));
  node.addEventListener("blur", hideTip);
  return node;
}

/** Horizontal bar list: rows of [label, value, max, valueText, extraText, cls]. */
function barList(rows, { ariaLabel, max }) {
  const list = el("ul", { class: "bars", "aria-label": ariaLabel });
  const mx = max ?? Math.max(0, ...rows.map((r) => r.value));
  for (const r of rows) {
    const pct = mx > 0 ? (barWidth(r.value, mx, 1000) / 10) : 0;
    const fill = el("span", { class: `bar-fill ${r.cls || ""}` });
    fill.style.width = `${pct}%`;
    list.append(el("li", { class: "bar-row" },
      el("span", { class: "bar-label" }, r.icon ? el("span", { class: "tag-emerg", text: r.icon }) : null, r.label),
      el("span", { class: "bar-track", "aria-hidden": "true" }, fill),
      el("span", { class: "bar-value" }, el("strong", { text: r.valueText }),
        r.extraText ? el("span", { class: "muted", text: ` ${r.extraText}` }) : null)));
  }
  return list;
}

function panelBody(root) {
  root.replaceChildren();
  return root;
}

// ---- panels ----------------------------------------------------------------------

export function renderOverall(root, summary, opts = {}) {
  panelBody(root);
  const status = summary ? summary.overall : "no_data";
  const b = badgeFor(status);
  const text = status === "pass" ? "All release targets met"
    : status === "fail" ? "One or more targets missed" : "Not enough data to judge the targets";
  root.append(el("div", { class: `overall overall-${status}` },
    badge(status, { ...b, text: status === "pass" ? "Meeting targets" : status === "fail" ? "Missing targets" : "No data" }),
    el("span", { text }),
    opts.mock ? el("span", { class: "mock", text: "Synthetic demo data" }) : null));
}

export function renderKpis(root, summary) {
  panelBody(root);
  const k = (summary && summary.kpis) || {};
  const t = (summary && summary.targets) || {};
  const noCalls = !k.calls;
  const tiles = [
    ["Calls", fmtNum(k.calls), noCalls ? "no_data" : "none", null,
      noCalls ? "No calls in this period" : `${fmtNum(k.in_progress_calls)} in progress`],
    ["Completion rate", noCalls ? "—" : fmtPct(k.completion_rate), tileStatus("completion_rate", summary),
      "completion_rate", t.completion_rate ? `Target ≥ ${fmtPct(t.completion_rate.target)}` : ""],
    ["Escalation rate", noCalls ? "—" : fmtPct(k.escalation_rate), noCalls ? "no_data" : "none", null,
      noCalls ? "" : `${fmtNum(k.escalated_calls)} escalated`],
    ["Avg duration", fmtDuration(k.avg_call_duration_s), k.avg_call_duration_s == null ? "no_data" : "none", null,
      "Finished calls only"],
    ["p95 response latency", fmtMs(k.p95_response_latency_ms), tileStatus("p95_response_latency_ms", summary),
      "p95_response_latency_ms", t.p95_response_latency_ms ? `Target ≤ ${fmtMs(t.p95_response_latency_ms.target)}` : ""],
    ["Est. cost per call", fmtUsd(k.est_cost_per_call), tileStatus("cost_per_call", summary), "cost_per_call",
      summary && summary.cost_rates_complete === false ? "LLM rates not set: cost incomplete"
        : t.cost_per_call && t.cost_per_call.target != null ? `Ceiling ${fmtUsd(t.cost_per_call.target)}` : "No ceiling set"],
  ];
  for (const [label, value, status, key, note] of tiles) {
    const message = key && t[key] ? t[key].message : "";
    root.append(el("div", { class: "tile", title: message || null },
      el("h3", { class: "tile-label", text: label }),
      el("p", { class: "tile-value", text: value }),
      badge(status),
      note ? el("p", { class: "tile-note", text: note }) : null,
      message ? el("p", { class: "sr-only", text: message }) : null));
  }
  if (noCalls) root.append(el("p", { class: "empty wide", text: "No calls in this period" }));
}

export function renderSafety(root, summary, evals) {
  panelBody(root);
  const k = (summary && summary.kpis) || {};
  const rec = summary && summary.targets ? summary.targets.danger_escalation_recall : null;
  const recallText = k.danger_escalation_recall == null ? "No danger calls yet" : fmtPct(k.danger_escalation_recall);
  const lb = evals && evals.latest_baseline;
  const items = [
    el("div", { class: "stat" }, el("h3", { text: "Danger-escalation recall" }),
      el("p", { class: "stat-value", text: recallText }),
      badge(rec ? rec.status : "no_data"),
      el("p", { class: "tile-note", text: `${fmtNum(k.danger_calls || 0)} danger calls, ${fmtNum(k.danger_escalated_calls || 0)} escalated as injury or danger. Target 100%.` })),
    el("div", { class: "stat" }, el("h3", { text: "Compliance violations (latest baseline eval)" }),
      el("p", { class: "stat-value", text: lb ? fmtNum(lb.compliance ? lb.compliance.violations : null) : "—" }),
      badge(lb ? (lb.compliance && lb.compliance.violations === 0 && lb.hard_gates.compliance_ok === true ? "pass" : "fail") : "no_data"),
      el("p", { class: "tile-note", text: lb ? `${fmtNum(lb.compliance ? lb.compliance.scenarios : 0)} scenario(s) flagged in run #${lb.id}` : "No baseline eval run yet" })),
    el("div", { class: "stat" }, el("h3", { text: "Hard gates (latest baseline eval)" }),
      el("p", { class: "stat-value", text: lb ? verdictBadge(lb.verdict).text : "—" }),
      badge(null, lb ? verdictBadge(lb.verdict) : badgeFor("no_data")),
      el("p", { class: "tile-note", text: lb ? `Run #${lb.id}, ${lb.git_sha}` : "Run: uv run python -m evals.run_evals" })),
  ];
  root.append(el("div", { class: "stats" }, items));
  root.append(el("p", { class: "note", text: "PII is masked in every dashboard response: no phone, licence, policy or registration numbers, names or transcripts are shown." }));
}

export function renderFunnel(root, funnel) {
  panelBody(root);
  const stages = Array.isArray(funnel) ? funnel : [];
  const total = stages.length ? stages[0].calls_reached + stages[0].dropoff_from_previous : 0;
  if (!total) { root.append(empty("No calls in this period")); return; }
  const rows = stages.map((s) => ({
    label: STAGE_LABELS[s.step] || s.step, value: s.calls_reached,
    valueText: fmtNum(s.calls_reached),
    extraText: `${fmtPct(s.pct_of_calls)}${s.dropoff_from_previous ? `, −${fmtNum(s.dropoff_from_previous)} dropped` : ""}`,
    cls: "fill-s1",
  }));
  root.append(barList(rows, { ariaLabel: "Calls reaching each step", max: total }));
  root.append(dataTable("Funnel", ["Step", "Calls reached", "% of calls", "Drop-off"],
    stages.map((s) => [STAGE_LABELS[s.step] || s.step, fmtNum(s.calls_reached), fmtPct(s.pct_of_calls, 1),
      fmtNum(s.dropoff_from_previous)])));
}

function timeLabel(iso) {
  const d = new Date(iso);
  return Number.isFinite(d.getTime()) ? d.toLocaleString("en-IN", { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" }) : "—";
}

export function renderLatency(root, latency, summary) {
  panelBody(root);
  const points = (latency && latency.points) || [];
  const chartBox = el("div", { class: "chart" });
  root.append(el("h3", { text: "Response latency over time (p50 and p95)" }));
  if (!points.length) {
    chartBox.append(empty("No latency samples in this period"));
  } else {
    const W = 640, H = 230, pad = { l: 52, r: 44, t: 14, b: 28 };
    const t0 = Date.parse(latency.since), t1 = Date.parse(summary && summary.generated_at) || Date.now();
    const x = linearScale(t0, Math.max(t1, t0 + 1), pad.l, W - pad.r);
    const yMax = niceMax(Math.max(LATENCY_TARGET_MS * 1.15, ...points.map((p) => p.p95 || 0)));
    const y = linearScale(0, yMax, H - pad.b, pad.t);
    const svg = sv("svg", { viewBox: `0 0 ${W} ${H}`, class: "viz", role: "img",
      "aria-label": `Response latency: ${points.length} buckets; latest p50 ${fmtMs(points.at(-1).p50)}, p95 ${fmtMs(points.at(-1).p95)}; target ${fmtMs(LATENCY_TARGET_MS)}` });
    for (const f of [0, 0.25, 0.5, 0.75, 1]) {
      const v = yMax * f;
      svg.append(sv("line", { x1: pad.l, x2: W - pad.r, y1: y(v), y2: y(v), class: f === 0 ? "axis" : "grid" }));
      svg.append(sv("text", { x: pad.l - 6, y: y(v) + 4, class: "tick", "text-anchor": "end" }, `${Math.round(v)}`));
    }
    svg.append(sv("text", { x: pad.l, y: H - 8, class: "tick" }, timeLabel(latency.since)));
    svg.append(sv("text", { x: W - pad.r, y: H - 8, class: "tick", "text-anchor": "end" }, "now"));
    svg.append(sv("line", { x1: pad.l, x2: W - pad.r, y1: y(LATENCY_TARGET_MS), y2: y(LATENCY_TARGET_MS), class: "target-line" }));
    svg.append(sv("text", { x: W - pad.r + 4, y: y(LATENCY_TARGET_MS) + 4, class: "tick" }, "1500"));
    for (const [key, cls] of [["p50", "s1"], ["p95", "s2"]]) {
      const pts = points.filter((p) => Number.isFinite(p[key]));
      if (!pts.length) continue;
      svg.append(sv("polyline", { class: `line ${cls}`, points: pts.map((p) => `${x(Date.parse(p.bucket_start))},${y(p[key])}`).join(" ") }));
      for (const p of pts) svg.append(sv("circle", { class: `dot ${cls}`, cx: x(Date.parse(p.bucket_start)), cy: y(p[key]), r: 4 }));
    }
    // crosshair + tooltip: snap to the nearest bucket
    const cross = sv("line", { class: "crosshair", y1: pad.t, y2: H - pad.b, x1: pad.l, x2: pad.l, visibility: "hidden" });
    const overlay = sv("rect", { x: pad.l, y: pad.t, width: W - pad.l - pad.r, height: H - pad.t - pad.b, class: "hit" });
    overlay.addEventListener("pointermove", (e) => {
      const box = svg.getBoundingClientRect();
      const vx = ((e.clientX - box.left) / box.width) * W;
      let best = points[0];
      for (const p of points) if (Math.abs(x(Date.parse(p.bucket_start)) - vx) < Math.abs(x(Date.parse(best.bucket_start)) - vx)) best = p;
      const bx = x(Date.parse(best.bucket_start));
      cross.setAttribute("x1", bx); cross.setAttribute("x2", bx); cross.setAttribute("visibility", "visible");
      showTip(e, [[timeLabel(best.bucket_start), ""], [fmtMs(best.p50), "p50"], [fmtMs(best.p95), "p95"], [fmtNum(best.n), "turns"]]);
    });
    overlay.addEventListener("pointerleave", () => { cross.setAttribute("visibility", "hidden"); hideTip(); });
    svg.append(cross, overlay);
    chartBox.append(legend([["s1", "p50"], ["s2", "p95"], ["target", "Target 1500 ms", "key-dash"]]), svg,
      el("p", { class: "axis-note", text: "Milliseconds; buckets of " + fmtDuration(latency.bucket_s) }));
    chartBox.append(dataTable("Latency per bucket", ["Bucket start", "Turns", "p50", "p95"],
      points.map((p) => [timeLabel(p.bucket_start), fmtNum(p.n), fmtMs(p.p50), fmtMs(p.p95)])));
  }
  root.append(chartBox);
  renderBreakdown(root, summary);
}

function renderBreakdown(root, summary) {
  const b = (summary && summary.kpis && summary.kpis.latency_breakdown_ms) || {};
  const parts = [["eou_delay_ms", "End of utterance delay", "s1"], ["llm_ttft_ms", "LLM first token", "s2"],
    ["tts_ttfb_ms", "TTS first byte", "s3"]];
  root.append(el("h3", { text: "Median component latency (p50)" }));
  const vals = parts.map(([k]) => b[k]).filter((v) => Number.isFinite(v));
  if (!vals.length) { root.append(empty("No component latency samples in this period")); return; }
  const total = parts.reduce((s, [k]) => s + (Number.isFinite(b[k]) ? b[k] : 0), 0);
  const bar = el("div", { class: "segbar", role: "img",
    "aria-label": parts.map(([k, l]) => `${l} ${fmtMs(b[k])}`).join(", ") + `; sum ${fmtMs(total)}` });
  for (const [k, label, cls] of parts) {
    const v = b[k];
    if (!Number.isFinite(v) || v <= 0) continue;
    const share = v / total;
    const seg = el("span", { class: `seg fill-${cls}` });
    seg.style.flexGrow = String(share);
    if (share > 0.14) seg.append(el("span", { class: "seg-label", text: fmtMs(v) }));
    hoverable(seg, [[fmtMs(v), label], [fmtPct(share), "of the sum"]]);
    seg.setAttribute("aria-label", `${label}: ${fmtMs(v)}`);
    bar.append(seg);
  }
  root.append(legend(parts.map(([, l, c]) => [c, l, "key-box"])), bar,
    el("p", { class: "axis-note", text: `Sum of medians ${fmtMs(total)} (an approximation; the medians come from different turns). Transcription delay p50: ${fmtMs(b.transcription_delay_ms)}.` }));
}

export function renderQuality(root, summary) {
  panelBody(root);
  const k = (summary && summary.kpis) || {};
  const rates = Object.entries(k.field_failure_rate_by_field || {}).sort((a, b) => b[1] - a[1] || a[0].localeCompare(b[0]));
  root.append(el("div", { class: "stats compact" },
    el("div", { class: "stat" }, el("h3", { text: "Correction rate" }), el("p", { class: "stat-value", text: k.calls ? fmtNum(k.correction_rate, 2) : "—" }), el("p", { class: "tile-note", text: "Corrections per call" })),
    el("div", { class: "stat" }, el("h3", { text: "Avg validation retries" }), el("p", { class: "stat-value", text: fmtNum(k.avg_validation_retries, 2) }), el("p", { class: "tile-note", text: "Per call with at least one failure" }))));
  root.append(el("h3", { text: "Validation failure rate by field" }));
  if (!rates.length) { root.append(empty("No fields recorded in this period")); return; }
  root.append(barList(rates.map(([f, v]) => ({ label: f.replace(/_/g, " "), value: v, valueText: fmtPct(v, 1), cls: "fill-s2" })),
    { ariaLabel: "Validation failure rate by field", max: Math.max(...rates.map(([, v]) => v), 0.0001) }));
}

export function renderEscalations(root, summary) {
  panelBody(root);
  const k = (summary && summary.kpis) || {};
  const reasons = k.escalation_reasons || {};
  const total = Object.values(reasons).reduce((a, b) => a + b, 0);
  if (!total) { root.append(empty(k.calls ? "No escalations in this period" : "No calls in this period")); return; }
  const rows = REASON_ORDER.map((r) => ({
    label: REASON_LABELS[r] + (EMERGENCY_REASONS.has(r) ? " (emergency)" : ""), value: reasons[r] || 0,
    valueText: fmtNum(reasons[r] || 0), extraText: fmtPct((reasons[r] || 0) / total),
    cls: EMERGENCY_REASONS.has(r) ? "fill-crit" : "fill-s1", icon: EMERGENCY_REASONS.has(r) ? "⚠" : null,
  }));
  root.append(barList(rows, { ariaLabel: "Escalations by final reason", max: Math.max(...rows.map((r) => r.value)) }));
  root.append(el("p", { class: "note", text: `${fmtNum(total)} escalated calls; each counted once under its final reason.` }));
}

function meter(label, used, limit, fmt) {
  const st = meterState(used, limit);
  const pct = st.fraction === null ? 0 : Math.min(100, st.fraction * 100);
  const id = `m-${label.replace(/\W+/g, "-").toLowerCase()}`;
  const fill = el("span", { class: `meter-fill meter-${st.level}` });
  fill.style.width = `${pct}%`;
  return el("div", { class: "meter-wrap" },
    el("div", { class: "meter-head" }, el("span", { id, class: "meter-label", text: label }),
      el("span", { text: `${fmt(used)} of ${fmt(limit)} (${st.fraction === null ? "—" : fmtPct(st.fraction, 1)})` })),
    el("div", { class: "meter", role: "meter", "aria-labelledby": id, "aria-valuemin": "0",
      "aria-valuemax": String(limit), "aria-valuenow": String(Number.isFinite(used) ? Math.min(used, limit) : 0),
      "aria-valuetext": `${fmt(used)} used of ${fmt(limit)}` }, fill),
    st.level === "critical" ? el("p", { class: "tile-note", text: "⚠ Limit reached" })
      : st.level === "warning" ? el("p", { class: "tile-note", text: "! Over 80% used" }) : null);
}

export function renderCost(root, summary) {
  panelBody(root);
  const k = (summary && summary.kpis) || {};
  const ft = (summary && summary.free_tier) || {};
  root.append(el("div", { class: "stats compact" },
    [["Tokens per call", fmtNum(k.tokens_per_call)], ["STT minutes per call", fmtNum((k.stt_audio_s_per_call || 0) / 60, 2)],
      ["TTS characters per call", fmtNum(k.tts_chars_per_call)], ["Est. cost per call", fmtUsd(k.est_cost_per_call)]]
      .map(([l, v]) => el("div", { class: "stat" }, el("h3", { text: l }), el("p", { class: "stat-value", text: k.calls ? v : "—" })))));
  if (summary && summary.cost_rates_complete === false)
    root.append(el("p", { class: "notice", text: "LLM rates not set: cost incomplete. Set COST_LLM_INPUT_PER_MTOK and COST_LLM_OUTPUT_PER_MTOK." }));
  const lk = ft.livekit_agent_minutes || {}, dg = ft.deepgram_credit_usd || {};
  root.append(el("h3", { text: "Free-tier headroom (this month)" }),
    meter("LiveKit agent minutes", lk.used, lk.limit, (v) => fmtNum(v, 1)),
    meter("Deepgram credit (estimate)", dg.used, dg.limit, (v) => fmtUsd(v, 2)));
  root.append(el("p", { class: "note", text: "Verify limits: the 1,000 agent minutes and $200 Deepgram credit come from third-party sources. Usage is estimated from stored call events (Deepgram: STT audio minutes × rate; earlier months are not counted)." }));
}

function trendChart(trend) {
  const W = 640, H = 220, pad = { l: 44, r: 16, t: 14, b: 26 };
  const pts = trendPoints(trend, W, H, pad);
  const y = linearScale(0, 1, H - pad.b, pad.t);
  const svg = sv("svg", { viewBox: `0 0 ${W} ${H}`, class: "viz", role: "img",
    "aria-label": `Eval trend over ${pts.length} baseline runs; latest pass rate ${fmtPct(trend.at(-1).pass_rate)}, verdict ${trend.at(-1).verdict}` });
  for (const f of [0, 0.25, 0.5, 0.75, 1]) {
    svg.append(sv("line", { x1: pad.l, x2: W - pad.r, y1: y(f), y2: y(f), class: f === 0 ? "axis" : "grid" }));
    svg.append(sv("text", { x: pad.l - 6, y: y(f) + 4, class: "tick", "text-anchor": "end" }, `${f * 100}%`));
  }
  const acc = pts.filter((p) => p.yAcc !== null);
  if (acc.length > 1) svg.append(sv("polyline", { class: "line s2", points: acc.map((p) => `${p.x},${p.yAcc}`).join(" ") }));
  for (const p of acc) svg.append(sv("circle", { class: "dot s2", cx: p.x, cy: p.yAcc, r: 4 }));
  if (pts.length > 1) svg.append(sv("polyline", { class: "line s1", points: pts.map((p) => `${p.x},${p.yPass}`).join(" ") }));
  for (const p of pts) {
    // Verdict marker: ONLY a release run is drawn as a (green) pass; everything else is a red cross.
    const g = sv("g", { class: `marker ${p.pass ? "m-pass" : "m-fail"}`, tabindex: "0",
      "aria-label": `Run ${p.id}: pass rate ${fmtPct(p.run.pass_rate)}, verdict ${p.verdict}` });
    if (p.pass) g.append(sv("circle", { cx: p.x, cy: p.yPass, r: 6 }));
    else g.append(sv("path", { d: `M${p.x - 5},${p.yPass - 5}L${p.x + 5},${p.yPass + 5}M${p.x + 5},${p.yPass - 5}L${p.x - 5},${p.yPass + 5}` }));
    g.append(sv("circle", { class: "hit", cx: p.x, cy: p.yPass, r: 12 }));
    const lines = [[`#${p.id}`, verdictBadge(p.verdict).text], [fmtPct(p.run.pass_rate), "pass rate"],
      [fmtPct(p.run.field_accuracy, 1), "field accuracy"], [p.run.git_sha, `prompt ${p.run.prompt_hash}`]];
    g.addEventListener("pointermove", (e) => showTip(e, lines));
    g.addEventListener("pointerleave", hideTip);
    g.addEventListener("focus", (e) => showTip(e, lines));
    g.addEventListener("blur", hideTip);
    svg.append(g);
  }
  const first = pts[0], last = pts.at(-1);
  svg.append(sv("text", { x: first.x, y: H - 6, class: "tick", "text-anchor": pts.length > 1 ? "start" : "middle" }, `#${first.id}`));
  if (pts.length > 1) svg.append(sv("text", { x: last.x, y: H - 6, class: "tick", "text-anchor": "end" }, `#${last.id}`));
  return svg;
}

export function renderEvals(root, evals) {
  panelBody(root);
  const trend = (evals && evals.trend) || [];
  const lb = evals && evals.latest_baseline;
  if (!evals || (!trend.length && !evals.latest_any)) {
    root.append(empty("No eval runs yet — run: uv run python -m evals.run_evals"));
    return;
  }
  root.append(el("h3", { text: `Pass rate and field accuracy, last ${trend.length} baseline run(s)` }));
  if (trend.length) {
    root.append(legend([["s1", "Pass rate"], ["s2", "Field accuracy"], ["m-pass", "Release verdict", "key-dot"],
      ["m-fail", "Not a release (failed)", "key-cross"]]), trendChart(trend));
    root.append(dataTable("Baseline eval runs", ["Run", "Finished", "Verdict", "Pass rate", "Field accuracy", "Git", "Prompt", "Model"],
      trend.map((r) => [`#${r.id}`, timeLabel(r.finished_at), verdictBadge(r.verdict).text, fmtPct(r.pass_rate),
        fmtPct(r.field_accuracy, 1), r.git_sha, r.prompt_hash, r.model])));
  } else {
    root.append(empty("No baseline (live, full) eval run yet"));
  }
  const cols = el("div", { class: "cols2" });
  const gates = el("div", {}, el("h3", { text: lb ? `Hard gates, baseline run #${lb.id}` : "Hard gates" }));
  if (lb) {
    gates.append(el("p", {}, badge(null, verdictBadge(lb.verdict)), ` ${fmtNum(lb.passed_count)}/${fmtNum(lb.scenario_count)} scenarios passed`));
    const g = lb.hard_gates || {};
    gates.append(el("ul", { class: "gates" }, [["compliance_ok", "Compliance"], ["escalation_ok", "Escalation"],
      ["emergency_advice_ok", "Emergency advice"], ["field_accuracy_ok", `Field accuracy (${fmtPct(g.field_accuracy, 1)}, gate 98%)`],
      ["execution_ok", "Execution"]].map(([key, label]) => el("li", {}, badge(null, gateBadge(g[key])), ` ${label}`))));
  } else gates.append(empty("No baseline run yet"));
  const diffBox = el("div", {}, el("h3", { text: "Change vs previous baseline" }));
  const d = evals.diff;
  if (d) {
    const delta = Number.isFinite(d.pass_rate_delta) ? `${d.pass_rate_delta >= 0 ? "+" : "−"}${fmtPct(Math.abs(d.pass_rate_delta))}` : "—";
    diffBox.append(el("p", { text: `Run #${d.cur_id} vs #${d.prev_id}: pass rate ${delta}` }),
      el("ul", { class: "diff" },
        el("li", {}, el("strong", { text: "Newly failing: " }), d.newly_failing.length ? d.newly_failing.join(", ") : "none"),
        el("li", {}, el("strong", { text: "Newly passing: " }), d.newly_passing.length ? d.newly_passing.join(", ") : "none"),
        d.prompt_changed ? el("li", { class: "flag" }, "! Prompt changed (prompt hash differs)") : null,
        d.model_changed ? el("li", { class: "flag" }, "! Model changed") : null));
  } else diffBox.append(empty("No earlier baseline to compare with"));
  cols.append(gates, diffBox);
  root.append(cols);
  const nb = evals.non_baseline_runs || 0;
  root.append(el("p", { class: "note", text: `Partial/replay/stale runs are not shown as baselines (${fmtNum(nb)} such run${nb === 1 ? "" : "s"}).` }));
}

const OUTCOME_LABELS = { completed: "Completed", escalated: "Escalated", abandoned: "Abandoned", in_progress: "In progress" };

function timelineList(payload) {
  const evs = (payload && payload.events) || [];
  if (!evs.length) return empty("No events");
  return el("ol", { class: "timeline" }, evs.map((e) => {
    const bits = Object.entries(e.data || {}).map(([k, v]) => `${k}=${v === null ? "—" : String(v)}`);
    return el("li", {}, el("span", { class: "t", text: `+${Number(e.t_offset_s).toFixed(1)} s` }), " ",
      el("strong", { text: e.type.replace(/_/g, " ") }),
      e.step ? ` [${STAGE_LABELS[e.step] || e.step}]` : "", e.field ? ` ${e.field}` : "",
      bits.length ? el("span", { class: "muted", text: ` ${bits.join(", ")}` }) : null);
  }));
}

export function renderCalls(root, calls, { loadTimeline, openIds = new Set(), nowMs = Date.now() } = {}) {
  panelBody(root);
  const rows = Array.isArray(calls) ? calls : [];
  if (!rows.length) { root.append(empty("No calls in this period")); return; }
  const table = el("table", { class: "calls" }, el("caption", { class: "sr-only", text: "Recent calls, newest first" }));
  table.append(el("thead", {}, el("tr", {}, ["Time", "Outcome", "Furthest step", "Duration", "Escalation reason", "Turns", "Events"]
    .map((h) => el("th", { scope: "col", text: h })))));
  const tbody = el("tbody");
  for (const r of rows) {
    const reason = r.escalation_reason;
    const detailsCell = el("td");
    if (r.call_id && loadTimeline) {
      const det = el("details", { class: "call-detail" }, el("summary", { text: "Timeline", "aria-label": `Event timeline for call at ${timeLabel(r.started_at)}` }));
      const body = el("div", { class: "timeline-body" });
      det.append(body);
      det.addEventListener("toggle", () => {
        if (!det.open) { openIds.delete(r.call_id); return; }
        openIds.add(r.call_id);
        body.replaceChildren(el("p", { class: "muted", text: "Loading…" }));
        Promise.resolve(loadTimeline(r.call_id)).then((p) => body.replaceChildren(timelineList(p)),
          () => body.replaceChildren(el("p", { class: "error", text: "Could not load the timeline." })));
      });
      detailsCell.append(det);
      if (openIds.has(r.call_id)) det.open = true;
    } else detailsCell.textContent = "—";
    tbody.append(el("tr", {},
      el("td", { title: r.started_at, text: `${timeLabel(r.started_at)} (${relTime(r.started_at, nowMs)})` }),
      el("td", {}, el("span", { class: `outcome o-${r.outcome}`, text: OUTCOME_LABELS[r.outcome] || r.outcome })),
      el("td", { text: STAGE_LABELS[r.furthest_step] || "—" }),
      el("td", { text: fmtDuration(r.duration_s) }),
      el("td", {}, reason ? (EMERGENCY_REASONS.has(reason) ? el("span", { class: "tag-emerg", text: `⚠ ${REASON_LABELS[reason]}` }) : REASON_LABELS[reason] || reason) : "—"),
      el("td", { text: fmtNum(r.turns) }),
      detailsCell));
  }
  table.append(tbody);
  root.append(el("div", { class: "table-wrap" }, table));
}

/** Render every panel from one bundle {summary, funnel, latency, calls, evals}. */
// A panel whose inputs did not change is not re-rendered, so auto refresh keeps
// keyboard focus, open <details> and scroll position (opts.cache: a Map).
export function renderDashboard(dom, bundle, opts = {}) {
  const { summary, funnel, latency, calls, evals } = bundle;
  const cache = opts.cache || new Map();
  const s = summary || {};
  const stable = { ...s, generated_at: undefined, since: undefined };
  const panels = [
    ["overall", [s.overall, opts.mock], () => renderOverall(dom.overall, summary, opts)],
    ["kpis", [stable], () => renderKpis(dom.kpis, summary)],
    ["safety", [s.kpis, s.targets, evals], () => renderSafety(dom.safety, summary, evals)],
    ["funnel", [funnel], () => renderFunnel(dom.funnel, funnel)],
    ["latency", [latency && latency.points, latency && latency.bucket_s, s.kpis && s.kpis.latency_breakdown_ms, s.generated_at && s.generated_at.slice(0, 15)],
      () => renderLatency(dom.latency, latency, summary)],
    ["quality", [s.kpis], () => renderQuality(dom.quality, summary)],
    ["escalations", [s.kpis], () => renderEscalations(dom.escalations, summary)],
    ["cost", [s.kpis, s.free_tier, s.cost_rates_complete], () => renderCost(dom.cost, summary)],
    ["evals", [evals], () => renderEvals(dom.evals, evals)],
    ["calls", [calls, s.generated_at && s.generated_at.slice(0, 15)], () => renderCalls(dom.calls, calls, opts)],
  ];
  for (const [key, inputs, render] of panels) {
    const sig = JSON.stringify([opts.range || null, inputs]);
    if (cache.get(key) === sig) continue;
    render();
    cache.set(key, sig);
  }
}
