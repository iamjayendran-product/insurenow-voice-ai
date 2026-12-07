import assert from "node:assert/strict";
import {
  badgeFor, barWidth, gateBadge, linearScale, meterState, niceMax, relTime, tileStatus, trendPoints, verdictBadge,
} from "../web/dashboard-render.js";
import { mockBundle } from "../web/dashboard-mock.js";

// badge classes from status; unknown is neutral, never green
assert.equal(badgeFor("pass").cls, "badge-pass");
assert.equal(badgeFor("fail").cls, "badge-fail");
assert.equal(badgeFor("no_data").cls, "badge-nodata");
assert.equal(badgeFor("weird").cls, "badge-nodata");
assert.equal(badgeFor(undefined).text, "No data");
for (const s of ["pass", "fail", "no_data"]) assert.ok(badgeFor(s).icon && badgeFor(s).text); // never colour alone

// verdict != release is never green
assert.equal(verdictBadge("release").cls, "badge-pass");
for (const v of ["failed", "partial", "stale", "", null, "pass", "RELEASE"]) assert.notEqual(verdictBadge(v).cls, "badge-pass", v);
assert.equal(gateBadge(true).cls, "badge-pass");
assert.equal(gateBadge(false).cls, "badge-fail");
assert.equal(gateBadge(null).cls, "badge-nodata");

// bar width / scales
assert.equal(barWidth(5, 10, 200), 100);
assert.equal(barWidth(0, 10, 200), 0);
assert.equal(barWidth(0.001, 10, 200), 2);   // visible minimum for > 0
assert.equal(barWidth(50, 10, 200), 200);    // clamped
assert.equal(barWidth(5, 0, 200), 0);
assert.equal(barWidth(NaN, 10, 200), 0);
assert.equal(niceMax(1725), 2000);
assert.equal(niceMax(1500), 2000);
assert.equal(niceMax(0.86), 1);
assert.equal(niceMax(0), 1);
assert.equal(niceMax(240), 250);
const sc = linearScale(0, 100, 0, 200);
assert.equal(sc(50), 100);

// relative time
const now = Date.parse("2026-11-10T12:00:00Z");
assert.equal(relTime("2026-11-10T11:59:50+00:00", now), "just now");
assert.equal(relTime("2026-11-10T11:55:00+00:00", now), "5 min ago");
assert.equal(relTime("2026-11-10T09:00:00+00:00", now), "3 h ago");
assert.equal(relTime("2026-11-08T12:00:00+00:00", now), "2 d ago");
assert.equal(relTime("garbage", now), "—");

// trend point mapping: oldest first, y inverted, only release marked pass
const pts = trendPoints([
  { id: 1, pass_rate: 1, field_accuracy: 0.99, verdict: "release" },
  { id: 2, pass_rate: 0.5, field_accuracy: null, verdict: "failed" },
  { id: 3, pass_rate: 1, field_accuracy: 1, verdict: "stale" },
], 640, 220, { l: 40, r: 20, t: 10, b: 10 });
assert.deepEqual(pts.map((p) => p.id), [1, 2, 3]);
assert.equal(pts[0].x, 40);
assert.equal(pts[2].x, 620);
assert.equal(pts[0].yPass, 10);
assert.equal(pts[1].yPass, 110);
assert.equal(pts[1].yAcc, null);
assert.deepEqual(pts.map((p) => p.pass), [true, false, false]);
assert.equal(trendPoints([{ id: 9, pass_rate: 1, verdict: "release" }], 100, 100, { l: 0, r: 0, t: 0, b: 0 })[0].x, 50);
assert.deepEqual(trendPoints(null, 100, 100), []);

// meters
assert.deepEqual(meterState(500, 1000), { fraction: 0.5, level: "ok" });
assert.equal(meterState(850, 1000).level, "warning");
assert.equal(meterState(1200, 1000).level, "critical");
assert.equal(meterState(undefined, 1000).level, "unknown");

// tiles: zero calls is no_data, not pass
assert.equal(tileStatus("completion_rate", { kpis: { calls: 0 }, targets: { completion_rate: { status: "no_data" } } }), "no_data");
assert.equal(tileStatus("escalation_rate", { kpis: { calls: 0 }, targets: {} }), "no_data");
assert.equal(tileStatus("escalation_rate", { kpis: { calls: 3 }, targets: {} }), "none");

// mock variants
const ok = mockBundle("1", "24h", now), bad = mockBundle("fail", "24h", now), none = mockBundle("empty", "24h", now);
assert.equal(ok.summary.kpis.calls, 40);
assert.equal(ok.summary.overall, "pass");
assert.equal(bad.summary.targets.danger_escalation_recall.status, "fail");
assert.equal(bad.summary.overall, "fail");
assert.equal(none.summary.kpis.calls, 0);
assert.equal(none.summary.overall, "no_data");
assert.equal(ok.funnel.length, 9);
assert.equal(ok.latency.points.length <= 500, true);
assert.ok(ok.calls.every((c) => /^call_[0-9a-f]{12}$/.test(c.call_id)));
assert.ok(bad.evals.trend.some((r) => r.verdict === "failed"));
console.log("ok");
