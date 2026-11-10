// Monitoring dashboard: live path (polls the /metrics and /evals API) and
// ?mock=1|fail|empty (synthetic bundle from dashboard-mock.js). Both feed the
// SAME renderDashboard. No data is logged and nothing is stored in the browser.
import { renderDashboard } from "./dashboard-render.js";

const $ = (id) => document.getElementById(id);
const params = new URLSearchParams(location.search);
const mockMode = params.get("mock");
const RANGES = new Set(["1h", "24h", "7d", "30d"]);
const REFRESH_MS = 10000;

const dom = {
  overall: $("overall"), kpis: $("kpis"), safety: $("safety"), funnel: $("funnel"), latency: $("latency"),
  quality: $("quality"), escalations: $("escalations"), cost: $("cost"), evals: $("evals"), calls: $("calls"),
};
const cache = new Map();
const openIds = new Set();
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
  const [summary, funnel, latency, calls, evals] = await Promise.all([
    getJson(`/metrics/summary?${q}`), getJson(`/metrics/funnel?${q}`), getJson(`/metrics/latency?${q}`),
    getJson(`/metrics/calls?${q}&limit=50`), getJson("/evals/summary"),
  ]);
  return { summary, funnel, latency, calls, evals };
}

const liveTimeline = (callId) => getJson(`/metrics/calls/${encodeURIComponent(callId)}/events`);

let mock = null;
async function source() {
  if (!mockMode) return { load: loadLive, timeline: liveTimeline };
  if (!mock) mock = await import("./dashboard-mock.js");
  return { load: async (since) => mock.mockBundle(mockMode, since), timeline: async (id) => mock.mockTimeline(id) };
}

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
    renderDashboard(dom, bundle, { cache, openIds, loadTimeline: src.timeline, mock: !!mockMode, range: since });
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
$("refresh").addEventListener("click", forceRefresh);
rangeSel.addEventListener("change", forceRefresh);
document.addEventListener("visibilitychange", () => { if (!document.hidden) refresh(); });
window.addEventListener("pagehide", () => { clearTimeout(timer); seq++; });
loop();
