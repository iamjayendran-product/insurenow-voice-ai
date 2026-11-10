// Rendering shared by the live path (app.js) and the mock replay (mock.js).
// All user-visible data goes in via textContent / createElement only.

export const STEPS = [
  ["CONSENT", "Consent"], ["SAFETY", "Safety"], ["POLICY", "Policy"], ["LOSS", "Loss"],
  ["NARRATIVE", "Narrative"], ["POLICE", "Police"], ["VEHICLE", "Vehicle"],
  ["CONFIRM", "Confirm"], ["DONE", "Done"],
];

export const FIELDS = [
  ["policy_number", "Policy number"], ["vehicle_registration", "Vehicle registration"],
  ["caller_name", "Your name"], ["caller_phone", "Contact number"],
  ["loss_type", "Type of loss"], ["loss_date", "Date of loss"], ["loss_time", "Time"],
  ["loss_place", "Place"], ["narrative", "What happened"], ["driver_name", "Driver"],
  ["driver_licence", "Driving licence"], ["driver_is_insured", "Driver is the insured"],
  ["injuries", "Anyone injured"], ["police_informed", "Police informed"],
  ["fir_number", "FIR number"], ["drivable", "Drivable"],
  ["vehicle_location", "Vehicle location"], ["garage_preference", "Preferred garage"],
];

const REASONS = {
  injury: "someone may be injured",
  danger: "there may be danger",
  validation: "some details could not be verified",
  caller_request: "you asked for a callback",
  distressed: "you seemed to need extra support",
  out_of_scope: "this is outside what Arun can help with",
};
const EMERGENCY = new Set(["injury", "danger"]);

export function reasonText(reason) {
  const key = String(reason || "").trim();
  return REASONS[key] || key.replace(/_/g, " ") || "a person will follow up";
}
export const isEmergency = (reason) => EMERGENCY.has(String(reason || "").trim());

export function formatValue(v) {
  if (v === null || v === undefined || v === "") return "";
  if (v === true) return "Yes";
  if (v === false) return "No";
  return String(v).replace(/_/g, " ");
}

const REDUCED = () =>
  typeof matchMedia === "function" && matchMedia("(prefers-reduced-motion: reduce)").matches;

function el(tag, cls, text) {
  const n = document.createElement(tag);
  if (cls) n.className = cls;
  if (text !== undefined) n.textContent = text;
  return n;
}

/** Build the static skeleton of the claim panel once. Returns a ui handle. */
export function buildPanel(root) {
  root.replaceChildren();
  const ui = { fields: {}, steps: {}, prev: {} };

  const steps = el("ol", "steps");
  steps.setAttribute("aria-label", "Claim progress");
  for (const [key, label] of STEPS) {
    const li = el("li", "step", label);
    li.dataset.step = key;
    steps.append(li);
    ui.steps[key] = li;
  }
  ui.stepsEl = steps;

  ui.banners = el("div", "banners");
  ui.banners.setAttribute("role", "status");
  ui.banners.setAttribute("aria-live", "polite");

  ui.card = el("div", "ref-card");
  ui.card.hidden = true;

  const dl = el("dl", "fields");
  for (const [key, label] of FIELDS) {
    const row = el("div", "field empty");
    const dt = el("dt", "label", label);
    const dd = el("dd", "value", "");
    const err = el("p", "field-error", "");
    err.hidden = true;
    row.append(dt, dd, err);
    dl.append(row);
    ui.fields[key] = { row, dd, err };
  }
  root.append(steps, ui.banners, ui.card, dl);
  return ui;
}

function setBanner(ui, kind, text) {
  ui.banners.replaceChildren();
  for (const [k, t] of text) {
    const b = el("div", `banner ${k}`);
    b.append(el("strong", "", t[0]), document.createTextNode(t[1] ? ` ${t[1]}` : ""));
    ui.banners.append(b);
  }
}

/** Apply one claim_state payload. Pure DOM update; ignores malformed input. */
export function applyClaimState(ui, state) {
  if (!state || typeof state !== "object") return;
  const step = String(state.step || "");
  const idx = STEPS.findIndex(([k]) => k === step);
  STEPS.forEach(([k], i) => {
    const li = ui.steps[k];
    const done = idx >= 0 && i < idx;
    li.classList.toggle("done", done);
    li.classList.toggle("current", i === idx);
    if (i === idx) li.setAttribute("aria-current", "step"); else li.removeAttribute("aria-current");
  });
  ui.stepsEl.classList.toggle("escalated", step === "ESCALATED");

  const draft = state.draft && typeof state.draft === "object" ? state.draft : {};
  for (const [key] of FIELDS) {
    const f = ui.fields[key];
    const text = formatValue(draft[key]);
    f.dd.textContent = text;
    f.row.classList.toggle("empty", !text);
    if (text && ui.prev[key] !== text) {
      ui.prev[key] = text;
      if (!REDUCED()) {
        f.row.classList.remove("flash");
        void f.row.offsetWidth;
        f.row.classList.add("flash");
      }
    }
    if (!text) delete ui.prev[key];
  }

  const lr = state.last_result;
  if (lr && typeof lr === "object" && FIELDS.some(([k]) => k === lr.field)) {
    const f = ui.fields[lr.field];
    if (lr.ok === false) {
      f.err.textContent = String(lr.reason || "That value was not accepted.");
      f.err.hidden = false;
      f.row.classList.add("invalid");
    } else {
      f.err.textContent = "";
      f.err.hidden = true;
      f.row.classList.remove("invalid");
    }
  }

  const banners = [];
  if (state.escalation_reason || step === "ESCALATED") {
    const r = state.escalation_reason;
    banners.push(["escalated", ["Callback requested:", reasonText(r)]]);
    if (isEmergency(r)) {
      banners.push(["emergency", ["Emergency:",
        "if anyone is in danger, call 112 (police and emergency) or 108 (ambulance) now."]]);
    }
  }
  setBanner(ui, "", banners);

  if (state.claim_reference) {
    ui.card.replaceChildren(
      el("p", "ref-title", "Claim registered"),
      el("p", "ref-number", String(state.claim_reference)),
      el("p", "ref-note", "A surveyor will contact you. Keep your RC, driving licence and policy copy ready."),
    );
    ui.card.hidden = false;
  } else {
    ui.card.hidden = true;
  }
}

/** Transcript with per-segment upsert so interim text can be replaced in place. */
export function createTranscript(container) {
  const segs = new Map();
  let stick = true;
  container.addEventListener("scroll", () => {
    stick = container.scrollTop + container.clientHeight >= container.scrollHeight - 24;
  });
  return {
    upsert(id, role, text, final) {
      if (!text) return;
      let s = segs.get(id);
      if (!s) {
        const row = el("div", `turn ${role === "user" ? "user" : "arun"}`);
        row.append(el("span", "who", role === "user" ? "You" : "Arun"));
        const body = el("span", "text", "");
        row.append(body);
        container.append(row);
        s = { row, body };
        segs.set(id, s);
      }
      s.body.textContent = text;
      s.row.classList.toggle("interim", !final);
      if (stick) container.scrollTop = container.scrollHeight;
    },
    clear() { segs.clear(); container.replaceChildren(); },
  };
}

const STATUS_LABELS = {
  idle: "Idle", connecting: "Connecting", connected: "Connected",
  speaking: "Arun is speaking", ended: "Call ended", error: "Error",
};
export function setStatus(pill, status) {
  pill.textContent = STATUS_LABELS[status] || status;
  pill.dataset.status = status;
}

export function showError(box, message) {
  box.textContent = message || "";
  box.hidden = !message;
}
