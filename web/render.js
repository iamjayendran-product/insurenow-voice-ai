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
  out_of_scope: "this is outside what David can help with",
};
const EMERGENCY = new Set(["injury", "danger"]);

export function reasonText(reason) {
  const key = String(reason || "").trim();
  return REASONS[key] || key.replace(/_/g, " ") || "a person will follow up";
}
export const isEmergency = (reason) => EMERGENCY.has(String(reason || "").trim());

const ENUM_FIELDS = new Set(["loss_type"]);
const YESNO_FIELDS = new Set(["driver_is_insured", "injuries", "police_informed", "drivable"]);

/** Free text (names, places, narrative, FIR) is shown verbatim; only enums are humanised. */
export function formatValue(key, v) {
  if (v === null || v === undefined || v === "") return "";
  if (v === true) return "Yes";
  if (v === false) return "No";
  const t = String(v);
  if (YESNO_FIELDS.has(key) && /^(yes|no)$/i.test(t.trim())) {
    const w = t.trim().toLowerCase();
    return w[0].toUpperCase() + w.slice(1);
  }
  return ENUM_FIELDS.has(key) ? t.replace(/_/g, " ") : t;
}

/** Index of the furthest real step reached; keeps progress when the step is ESCALATED (idx -1). */
export function reachedIndex(idx, prev = -1) {
  return idx >= 0 ? idx : prev;
}

/**
 * Decides which transcript source wins. livekit-agents may send both the new text
 * streams and the legacy Transcription packet (the JS client does not advertise the
 * protocol that suppresses the legacy one), so once a stream segment is seen the
 * legacy events are ignored to avoid duplicated lines.
 */
export function createSourceGate() {
  let streamSeen = false;
  return {
    allowLegacy: () => !streamSeen,
    noteStream() { const first = !streamSeen; streamSeen = true; return first; },
  };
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
  const ui = { fields: {}, steps: {}, prev: {}, reached: -1 };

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

  ui.alerts = el("div", "banners");
  ui.alerts.setAttribute("role", "alert");
  // Always-present polite live region; the card is added when the reference arrives.
  ui.card = el("div", "ref-wrap");
  ui.card.setAttribute("role", "status");
  ui.card.setAttribute("aria-live", "polite");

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
  root.append(steps, ui.alerts, ui.banners, ui.card, dl);
  return ui;
}

function fillBanners(container, list) {
  container.replaceChildren();
  for (const [k, head, rest] of list) {
    const b = el("div", `banner ${k}`);
    b.append(el("strong", "", head), document.createTextNode(` ${rest}`));
    container.append(b);
  }
}

/** Apply one claim_state payload. Pure DOM update; ignores malformed input. */
export function applyClaimState(ui, state) {
  if (!state || typeof state !== "object") return;
  const step = String(state.step || "");
  const idx = STEPS.findIndex(([k]) => k === step);
  const escalated = step === "ESCALATED";
  ui.reached = reachedIndex(idx, ui.reached);
  STEPS.forEach(([k], i) => {
    const li = ui.steps[k];
    li.classList.toggle("done", i < ui.reached);
    li.classList.toggle("current", !escalated && i === idx);
    li.classList.toggle("stopped", escalated && i === ui.reached);
    if (!escalated && i === idx) li.setAttribute("aria-current", "step"); else li.removeAttribute("aria-current");
  });
  ui.stepsEl.classList.toggle("escalated", escalated);

  const draft = state.draft && typeof state.draft === "object" ? state.draft : {};
  for (const [key] of FIELDS) {
    const f = ui.fields[key];
    const text = formatValue(key, draft[key]);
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

  const notices = [], alerts = [];
  if (state.escalation_reason || escalated) {
    const r = state.escalation_reason;
    notices.push(["escalated", "Callback requested:", reasonText(r)]);
    if (isEmergency(r)) {
      alerts.push(["emergency", "Emergency:",
        "if anyone is in danger, call 112 (police and emergency) or 108 (ambulance) now."]);
    }
  }
  fillBanners(ui.banners, notices);
  fillBanners(ui.alerts, alerts);

  if (state.claim_reference) {
    const card = el("div", "ref-card");
    card.append(
      el("p", "ref-title", "Claim registered"),
      el("p", "ref-number", String(state.claim_reference)),
      el("p", "ref-note", "A surveyor will contact you. Keep your RC, driving licence and policy copy ready."),
    );
    ui.card.replaceChildren(card);
  } else {
    ui.card.replaceChildren();
  }
}

/**
 * Visual transcript with per-segment upsert (interim text is replaced in place).
 * The visible log is not a live region; only FINAL lines are copied once into the
 * separate screen-reader announcer so partial text is never read out.
 */
export function createTranscript(container, announcer) {
  const segs = new Map();
  const announced = new Set();
  let stick = true;
  container.addEventListener("scroll", () => {
    stick = container.scrollTop + container.clientHeight >= container.scrollHeight - 24;
  });
  return {
    upsert(id, role, text, final) {
      if (!text) return;
      const who = role === "user" ? "You" : "David";
      let s = segs.get(id);
      if (!s) {
        const row = el("div", `turn ${role === "user" ? "user" : "david"}`);
        row.append(el("span", "who", who));
        const body = el("span", "text", "");
        row.append(body);
        container.append(row);
        s = { row, body };
        segs.set(id, s);
      }
      s.body.textContent = text;
      s.row.classList.toggle("interim", !final);
      if (final && announcer && !announced.has(id)) {
        announced.add(id);
        announcer.append(el("p", "", `${who}: ${text}`));
        while (announcer.childElementCount > 6) announcer.firstElementChild.remove();
      }
      if (stick) container.scrollTop = container.scrollHeight;
    },
    removeWhere(prefix) {
      for (const [id, s] of [...segs]) {
        if (id.startsWith(prefix)) { s.row.remove(); segs.delete(id); announced.delete(id); }
      }
    },
    clear() { segs.clear(); announced.clear(); container.replaceChildren(); announcer?.replaceChildren(); },
  };
}

const STATUS_LABELS = {
  idle: "Idle", connecting: "Connecting", connected: "Connected",
  speaking: "David is speaking", ended: "Call ended", error: "Error",
};
export function setStatus(pill, status) {
  pill.textContent = STATUS_LABELS[status] || status;
  pill.dataset.status = status;
}

export function showError(box, message) {
  box.textContent = message || "";
  box.hidden = !message;
}
