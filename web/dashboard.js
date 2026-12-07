// Monitoring dashboard: live path (polls the /metrics and /evals API) and
// ?mock=1|fail|empty (synthetic bundle from dashboard-mock.js). Both feed the
// SAME renderDashboard. Two views share the page, chosen by the URL hash:
//   #/overview            the KPI panels
//   #/calls[/call_<id>]   every call, with one call's details on the right
// No data is logged and nothing is stored in the browser.
import { renderDashboard } from "./dashboard-render.js";
import { OUTCOME_FILTERS, countByFilter, filterCalls, parseRoute } from "./calls-logic.js";
import { renderAssistantStrip, renderCallDetail, renderCallMessage, renderCallsList } from "./call-detail.js";

const $ = (id) => document.getElementById(id);
const params = new URLSearchParams(location.search);
const mockMode = params.get("mock");
const RANGES = new Set(["1h", "24h", "7d", "30d"]);
const REFRESH_MS = 10000;
const RECENT_ROWS = 10;      // Overview "Recent calls" shows the latest few; the Calls view shows all

const dom = {
  overall: $("overall"), kpis: $("kpis"), safety: $("safety"), funnel: $("funnel"), latency: $("latency"),
  quality: $("quality"), escalations: $("escalations"), cost: $("cost"), evals: $("evals"), calls: $("calls"),
};
const cache = new Map();
const rangeSel = $("range");

function range() {
  return RANGES.has(rangeSel.value) ? rangeSel.value : "24h";
}

async function getJson(path) {
  const res = await fetch(path, { cache: "no-store" });
  if (!res.ok) throw new Error(`HTTP ${res.status}`);
  return res.json();
}

async function loadLive(since) {
  const q = `since=${encodeURIComponent(since)}`;
  const [summary, funnel, latency, calls, evals, assistant] = await Promise.all([
    getJson(`/metrics/summary?${q}`), getJson(`/metrics/funnel?${q}`), getJson(`/metrics/latency?${q}`),
    getJson(`/metrics/calls?${q}&limit=200`), getJson("/evals/summary"),
    getJson("/metrics/assistant").catch(() => null),          // the strip is optional and must not delay a refresh
  ]);
  return { summary, funnel, latency, calls, evals, assistant };
}

const liveDetail = (callId) => getJson(`/metrics/calls/${encodeURIComponent(callId)}`);
const liveContent = (callId) => getJson(`/metrics/calls/${encodeURIComponent(callId)}/content`);

let mock = null;
async function source() {
  if (!mockMode) return { load: loadLive, detail: liveDetail, content: liveContent };
  if (!mock) mock = await import("./dashboard-mock.js");
  return { load: async (since) => mock.mockBundle(mockMode, since), detail: async (id) => mock.mockDetail(id, mockMode),
    content: async (id) => mock.mockContent(id, mockMode) };
}

// ---- Calls view state -----------------------------------------------------------------------

let route = parseRoute(location.hash);
const filters = { outcome: "all", query: "", type: "all" };
let allCalls = [];
let detailSig = null;      // JSON of the detail on screen, so a refresh only redraws when it changed
let detailId = null;
let detailSeq = 0;

const layout = $("calls-layout");
const chipsEl = $("call-filters");
const searchEl = $("call-search");
const typeEl = $("call-type");
const detailEl = $("call-detail");

function buildChips() {
  chipsEl.replaceChildren(...OUTCOME_FILTERS.map((f) => {
    const b = document.createElement("button");
    b.type = "button";
    b.className = "chip";
    b.dataset.filter = f.key;
    b.addEventListener("click", () => { filters.outcome = f.key; renderList(); });
    return b;
  }));
}

function renderList() {
  const counts = countByFilter(allCalls);
  for (const b of chipsEl.children) {
    const key = b.dataset.filter;
    const label = OUTCOME_FILTERS.find((f) => f.key === key).label;
    b.textContent = `${label} ${counts[key]}`;
    b.setAttribute("aria-pressed", String(filters.outcome === key));
  }
  const shown = filterCalls(allCalls, filters);
  renderCallsList($("call-list"), shown, {
    selectedId: route.callId,
    emptyText: allCalls.length ? "No calls match these filters" : "No calls in this period",
  });
  $("calls-count").textContent = allCalls.length ? String(allCalls.length) : "";
}

async function showDetail(force = false) {
  const id = route.callId;
  if (!id) { detailId = null; detailSig = null; detailSeq++; renderCallMessage(detailEl, "Select a call to see its journey, fields, response times and events."); return; }
  const mine = ++detailSeq;
  if (id !== detailId) { detailSig = null; renderCallMessage(detailEl, "Loading…"); }
  detailId = id;
  try {
    const src = await source();
    // The content is what the caller said; if it cannot be loaded the other tabs still work.
    const [d, content] = await Promise.all([src.detail(id), src.content(id).catch(() => null)]);
    if (mine !== detailSeq) return;                 // another call was picked meanwhile
    const sig = JSON.stringify([d, content, route.tab]);
    if (!force && sig === detailSig) return;        // unchanged: keep scroll position and open sections
    detailSig = sig;
    renderCallDetail(detailEl, d, content, { tab: route.tab });
  } catch {
    if (mine !== detailSeq) return;
    detailSig = null;
    renderCallMessage(detailEl, "Could not load this call. It may be outside the data kept, or the server is unavailable.", { error: true });
  }
}

function applyRoute() {
  const calls = route.view === "calls";
  $("view-overview").hidden = calls;
  $("view-calls").hidden = !calls;
  $("tab-overview").setAttribute("aria-current", calls ? "false" : "page");
  $("tab-calls").setAttribute("aria-current", calls ? "page" : "false");
  layout.classList.toggle("has-selection", !!route.callId);
  if (calls) { renderList(); showDetail(); }
}

window.addEventListener("hashchange", () => {
  const next = parseRoute(location.hash);
  const changed = next.callId !== route.callId;
  route = next;
  applyRoute();
  if (changed && next.callId) detailEl.scrollIntoView({ block: "start" });
});
searchEl.addEventListener("input", () => { filters.query = searchEl.value; renderList(); });
typeEl.addEventListener("change", () => { filters.type = typeEl.value; renderList(); });

// ---- refresh loop -------------------------------------------------------------------------------

let seq = 0, timer = null, inFlight = 0;

// Auto refresh never overlaps a running fetch; a user action (Refresh, range
// change) starts a new one at once and the older response is ignored.
async function refresh(force = false) {
  if (inFlight && !force) return;
  const mine = ++seq;
  inFlight = mine;
  const err = $("error");
  const since = range();
  try {
    const src = await source();
    const bundle = await src.load(since);
    if (mine !== seq) return;      // a newer request (e.g. range change) started: drop this one
    allCalls = Array.isArray(bundle.calls) ? bundle.calls : [];
    renderAssistantStrip($("assistant-strip"), bundle.assistant || null);
    renderDashboard(dom, { ...bundle, calls: allCalls.slice(0, RECENT_ROWS) },
      { cache, mock: !!mockMode, range: since });
    if (route.view === "calls") { renderList(); showDetail(); } else $("calls-count").textContent = allCalls.length ? String(allCalls.length) : "";
    $("updated").textContent = `Last updated ${new Date().toLocaleTimeString()}`;
    err.hidden = true;
  } catch {
    if (mine !== seq) return;
    err.textContent = "Could not load dashboard data from the server. Will retry.";
    err.hidden = false;
  } finally {
    if (inFlight === mine) inFlight = 0;
  }
}

async function loop() {
  if (!document.hidden) await refresh();
  timer = setTimeout(loop, REFRESH_MS);
}

const forceRefresh = () => refresh(true);

if (mockMode) $("mock-note").hidden = false;
buildChips();
applyRoute();
$("refresh").addEventListener("click", forceRefresh);
rangeSel.addEventListener("change", forceRefresh);
document.addEventListener("visibilitychange", () => { if (!document.hidden) refresh(); });
window.addEventListener("pagehide", () => { clearTimeout(timer); seq++; detailSeq++; });
loop();
