// Call Cost and Latency Summary tabs. DOM built with createElement / createElementNS only.
import { el, fmtDuration, fmtMs, fmtNum, fmtUsd } from "./dashboard-render.js";
import { donutSegments } from "./calls-logic.js";
import { note, section, tile } from "./call-tabs.js";

const SVGNS = "http://www.w3.org/2000/svg";
const sv = (tag, attrs = {}) => {
  const n = document.createElementNS(SVGNS, tag);
  for (const [k, v] of Object.entries(attrs)) n.setAttribute(k, String(v));
  return n;
};

let costMode = "currency";   // kept across the 10 s refresh so the toggle does not snap back

const usdText = (v) => (v === null || v === undefined ? "rate not set" : fmtUsd(v));
const QTY = {
  stt: (d) => `${fmtNum(d.audio_s, 0)} s of audio`,
  llm: (d) => `${fmtNum(d.prompt_tokens)} prompt · ${fmtNum(d.cached_tokens)} cached · ${fmtNum(d.completion_tokens)} completion tokens`,
  tts: (d) => `${fmtNum(d.characters)} characters`,
  platform: (d) => `${fmtNum(d.minutes, 2)} minutes`,
};

function donut(items, total) {
  const segs = donutSegments(items);
  const svg = sv("svg", { viewBox: "0 0 120 120", class: "donut", role: "img",
    "aria-label": segs.length ? `Cost split: ${segs.map((s) => `${s.key} ${s.pct.toFixed(1)}%`).join(", ")}` : "No cost to show" });
  const R = 46, C = 60;
  const pt = (f) => [C + R * Math.sin(2 * Math.PI * f), C - R * Math.cos(2 * Math.PI * f)];
  if (!segs.length) svg.append(sv("circle", { cx: C, cy: C, r: R, class: "donut-empty", fill: "none", "stroke-width": 14 }));
  for (const s of segs) {
    if (s.end - s.start >= 0.9999) { svg.append(sv("circle", { cx: C, cy: C, r: R, class: `donut-seg ds-${s.key}`, fill: "none", "stroke-width": 14 })); continue; }
    const [x1, y1] = pt(s.start), [x2, y2] = pt(s.end);
    svg.append(sv("path", { d: `M ${x1} ${y1} A ${R} ${R} 0 ${s.end - s.start > 0.5 ? 1 : 0} 1 ${x2} ${y2}`, class: `donut-seg ds-${s.key}`, fill: "none", "stroke-width": 14 }));
  }
  const label = sv("text", { x: C, y: C + 2, "text-anchor": "middle", class: "donut-total" });
  label.textContent = total === null ? "—" : fmtUsd(total, 2);
  const sub = sv("text", { x: C, y: C + 16, "text-anchor": "middle", class: "donut-sub" });
  sub.textContent = "Total cost";
  svg.append(label, sub);
  return svg;
}

export function costTab(d, redraw) {
  const cb = d.cost_breakdown;
  const known = cb.items.filter((i) => i.usd !== null).length;
  const toggle = el("div", { class: "seg-toggle", role: "group", "aria-label": "Cost display" },
    [["currency", "Currency"], ["quantity", "Quantity"]].map(([key, label]) => {
      const b = el("button", { type: "button", class: "seg-btn", "aria-pressed": costMode === key ? "true" : "false", text: label });
      b.addEventListener("click", () => { costMode = key; redraw(); });
      return b;
    }));
  const legend = el("ul", { class: "cost-legend" }, cb.items.map((i) => el("li", {},
    el("span", { class: `dot ds-bg-${i.key}`, "aria-hidden": "true" }), el("span", { class: "cost-name", text: i.label }),
    el("span", { class: "cost-val", text: costMode === "currency" ? usdText(i.usd) : QTY[i.key](i.detail) }),
    costMode === "currency" && i.pct !== null ? el("span", { class: "muted", text: ` ${i.pct.toFixed(1)}%` }) : null)));
  const cards = el("div", { class: "cost-cards" }, cb.items.map((i) => el("div", { class: "tile cost-card" },
    el("p", { class: "tile-label" }, el("span", { class: `dot ds-bg-${i.key}`, "aria-hidden": "true" }), ` ${i.label}`),
    el("p", { class: "tile-value", text: usdText(i.usd) }),
    el("p", { class: "tile-note", text: `${i.pct !== null ? `${i.pct.toFixed(1)}% of total · ` : ""}${QTY[i.key](i.detail)}` }))));
  return section("Cost Breakdown", toggle,
    el("div", { class: "tiles" },
      tile("Total Cost", cb.total_usd === null ? "—" : fmtUsd(cb.total_usd, 4), cb.complete ? "all rates set" : "partial: some rates not set"),
      tile("Duration", d.ended_at ? fmtDuration(d.duration_s) : `${fmtDuration(d.duration_s)} so far`),
      tile("Categories", `${known} of ${cb.items.length}`, "with a known cost")),
    el("div", { class: "cost-main" }, donut(cb.items, cb.total_usd), legend),
    cb.complete ? null : note("A category shows “rate not set” until its price is set in .env (COST_* variables). The total adds up only the known categories."),
    cards);
}

const LAT_COLORS = ["transcriber", "endpointing", "llm", "voice", "transport"];

export function latencyTab(d, perTurn) {
  const ls = d.latency_summary;
  const known = ls.components.filter((c) => Number.isFinite(c.avg_ms) && c.avg_ms > 0);
  const total = known.reduce((a, c) => a + c.avg_ms, 0);
  const bar = el("div", { class: "lat-bar", role: "img",
    "aria-label": known.length ? `Average latency by component: ${known.map((c) => `${c.label} ${fmtMs(c.avg_ms)}`).join(", ")}` : "No latency data" },
  known.map((c) => { const seg = el("span", { class: `lat-seg lc-${c.key}`, title: `${c.label}: ${fmtMs(c.avg_ms)}` }); seg.style.width = `${(c.avg_ms / total) * 100}%`; return seg; }));
  const cards = el("div", { class: "lat-cards" }, ls.components.map((c) => el("div", { class: "tile lat-card" },
    el("p", { class: "tile-label" }, el("span", { class: `dot lc-${c.key}`, "aria-hidden": "true" }), ` ${c.label}`),
    el("p", { class: "tile-value", text: Number.isFinite(c.avg_ms) ? fmtMs(c.avg_ms) : "—" }),
    el("p", { class: "tile-note", text: Number.isFinite(c.avg_ms) ? "Avg latency" : c.key === "transport" ? "not measured" : "no data" }))));
  return el("div", {},
    section("Latency Summary",
      el("div", { class: "tiles" }, tile("Turns", fmtNum(ls.turns)), tile("Avg Turn", fmtMs(ls.avg_turn_ms))),
      el("h4", { text: "Latency Breakdown" }), bar, cards,
      note("Component averages can overlap, so they may not add up to the average turn.")),
    perTurn);
}
