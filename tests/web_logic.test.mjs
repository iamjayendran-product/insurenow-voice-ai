import assert from "node:assert/strict";
import { createSourceGate, formatValue, reasonText, reachedIndex } from "../web/render.js";

// transcript source dedupe
const g = createSourceGate();
assert.equal(g.allowLegacy(), true);
assert.equal(g.noteStream(), true);   // first stream segment: caller should drop legacy lines
assert.equal(g.noteStream(), false);
assert.equal(g.allowLegacy(), false);

// value formatting: free text verbatim, enums humanised, yes/no capitalised
assert.equal(formatValue("narrative", "hit the pole_near gate"), "hit the pole_near gate");
assert.equal(formatValue("loss_place", "MG_Road"), "MG_Road");
assert.equal(formatValue("fir_number", "FIR_12/2026"), "FIR_12/2026");
assert.equal(formatValue("loss_type", "own_damage"), "own damage");
assert.equal(formatValue("injuries", "no"), "No");
assert.equal(formatValue("police_informed", true), "Yes");
assert.equal(formatValue("drivable", false), "No");
assert.equal(formatValue("caller_name", null), "");
assert.equal(reasonText("caller_request"), "you asked for a callback");

// progress is kept when escalated (idx -1)
assert.equal(reachedIndex(2, -1), 2);
assert.equal(reachedIndex(-1, 2), 2);
assert.equal(reachedIndex(-1, -1), -1);
console.log("ok");
