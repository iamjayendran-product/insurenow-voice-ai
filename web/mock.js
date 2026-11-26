// Scripted replay for ?mock=1 and ?mock=escalate. No LiveKit, no token.
const D = (o) => ({
  policy_number: null, vehicle_registration: null, caller_name: null, caller_phone: null,
  loss_type: null, loss_date: null, loss_time: null, loss_place: null, narrative: null,
  driver_name: null, driver_licence: null, driver_is_insured: null, injuries: null,
  police_informed: null, fir_number: null, drivable: null, vehicle_location: null,
  garage_preference: null, ...o,
});
const S = (step, draft, extra = {}) => ({
  type: "claim_state", step, draft: D(draft), escalation_reason: null,
  claim_reference: null, last_result: null, ...extra,
});
const a = (t, text) => ({ t, kind: "turn", role: "david", text });
const u = (t, text) => ({ t, kind: "turn", role: "user", text });
const s = (t, state) => ({ t, kind: "state", state });

const happyDraft = {};
const step = (patch) => Object.assign(happyDraft, patch) && { ...happyDraft };

export const HAPPY = [
  a(300, "Hello, this is David from InsureNow. This call may be recorded to help with your claim. Is that okay?"),
  u(2200, "Yes, that's fine."),
  s(2800, S("SAFETY", {})),
  a(3000, "Thank you. First, is anyone hurt?"),
  u(4800, "No, everyone is fine."),
  s(5400, S("POLICY", step({ injuries: "no" }), { last_result: { field: "injuries", ok: true, reason: null } })),
  a(5600, "Glad to hear it. Please tell me your policy number."),
  u(7400, "IN-AUTO-1001"),
  s(8000, S("POLICY", step({ policy_number: "IN-AUTO-1001", caller_name: "Rajesh Kumar" }))),
  a(8200, "Thank you, Mr Kumar. And your vehicle registration?"),
  u(10000, "MH 12 AB 1234"),
  s(10600, S("LOSS", step({ vehicle_registration: "MH12AB1234" }))),
  a(10800, "What type of loss was this?"),
  u(12400, "My car hit a pole. Own damage."),
  s(13000, S("LOSS", step({ loss_type: "own_damage" }))),
  u(14200, "It was yesterday evening around seven, on MG Road in Pune."),
  s(14800, S("NARRATIVE", step({ loss_date: "2026-11-09", loss_time: "19:00", loss_place: "MG Road, Pune" }))),
  a(15000, "Please tell me briefly what happened."),
  u(16800, "I was turning and misjudged the pole, the front bumper is damaged."),
  s(17400, S("POLICE", step({ narrative: "Turning, misjudged a pole; front bumper damaged.", driver_name: "Rajesh Kumar", driver_licence: "MH1220190012345", driver_is_insured: true, caller_phone: "+91 98XXXXXX10" }))),
  a(17600, "Was the police informed?"),
  u(19000, "No, not needed for this."),
  s(19600, S("VEHICLE", step({ police_informed: false }))),
  a(19800, "Is the vehicle drivable, and where is it now?"),
  u(21400, "Yes, drivable. It's parked at my home in Kothrud."),
  s(22000, S("CONFIRM", step({ drivable: true, vehicle_location: "Home, Kothrud, Pune", garage_preference: "Any network garage" }))),
  a(22200, "Let me confirm the details. Shall I register this claim?"),
  u(24000, "Yes, please."),
  s(24800, S("DONE", step({}), { claim_reference: "CLM-2026-000042" })),
  a(25000, "Your claim reference is C L M, 2026, 0 0 0 0 4 2. A surveyor will contact you soon."),
];

export const ESCALATE = [
  a(300, "Hello, this is David from InsureNow. Is it okay to record this call?"),
  u(2000, "Yes."),
  s(2500, S("SAFETY", {})),
  a(2700, "Is anyone hurt?"),
  u(4200, "No. Policy is IN-AUTO-1003."),
  s(4800, S("POLICY", { injuries: "no", policy_number: "IN-AUTO-1003" })),
  a(5000, "And the vehicle registration?"),
  u(6600, "DL 8 C AF 9999"),
  s(7200, S("POLICY", { injuries: "no", policy_number: "IN-AUTO-1003" },
    { last_result: { field: "vehicle_registration", ok: false, reason: "That registration does not match the policy." } })),
  a(7400, "That registration does not match this policy. Could you check it again?"),
  u(9200, "Sorry, DL 8 C AF 2468."),
  s(9800, S("LOSS", { injuries: "no", policy_number: "IN-AUTO-1003", vehicle_registration: "DL8CAF2468" },
    { last_result: { field: "vehicle_registration", ok: true, reason: null } })),
  u(11400, "Actually, my passenger is hurt, he is bleeding."),
  s(12000, S("ESCALATED", { injuries: "yes", policy_number: "IN-AUTO-1003", vehicle_registration: "DL8CAF2468" },
    { escalation_reason: "injury", last_result: { field: "injuries", ok: true, reason: null } })),
  a(12200, "Please call 108 for an ambulance right away. I am also requesting a callback for you."),
];

export const SCRIPTS = { "1": HAPPY, happy: HAPPY, escalate: ESCALATE };

/** Plays a script through the supplied sinks; returns a stop() function. */
export function playMock(name, sinks, speed = 1) {
  const script = SCRIPTS[name] || HAPPY;
  const timers = [];
  let n = 0;
  for (const ev of script) {
    timers.push(setTimeout(() => {
      if (ev.kind === "turn") {
        const id = `mock-${n++}`;
        sinks.turn(id, ev.role, ev.text, true);
      } else sinks.state(ev.state);
    }, ev.t / speed));
  }
  timers.push(setTimeout(() => sinks.done && sinks.done(), (script[script.length - 1].t + 800) / speed));
  return () => timers.forEach(clearTimeout);
}
