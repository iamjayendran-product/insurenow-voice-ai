const CLAIM_COLS = [
  ["reference", "Reference"], ["created_at", "Created"], ["loss_type", "Loss type"],
  ["policy_number", "Policy"], ["caller_name", "Caller"], ["loss_date", "Loss date"],
  ["loss_place", "Place"], ["injuries", "Injuries"], ["police_informed", "Police"],
  ["drivable", "Drivable"],
];
const CB_COLS = [
  ["id", "ID"], ["created_at", "Created"], ["reason", "Reason"],
  ["preferred_window", "Preferred window"], ["phone", "Phone"], ["language", "Language"],
];

const $ = (id) => document.getElementById(id);

const ENUM = new Set(["loss_type", "reason"]);
const YESNO = new Set(["injuries", "police_informed", "drivable", "driver_is_insured"]);

function cell(key, v) {
  if (v === null || v === undefined || v === "") return "-";
  if (v === true) return "Yes";
  if (v === false) return "No";
  if (typeof v === "object") return "";
  const t = String(v);
  if (YESNO.has(key) && /^(yes|no)$/i.test(t.trim())) return t.trim()[0].toUpperCase() + t.trim().slice(1).toLowerCase();
  return ENUM.has(key) ? t.replace(/_/g, " ") : t;
}

function renderTable(table, cols, rows, emptyText) {
  table.replaceChildren();
  if (!rows.length) {
    const p = document.createElement("caption");
    p.textContent = emptyText;
    table.append(p);
    return;
  }
  const head = document.createElement("tr");
  for (const [, label] of cols) {
    const th = document.createElement("th");
    th.scope = "col";
    th.textContent = label;
    head.append(th);
  }
  const thead = document.createElement("thead");
  thead.append(head);
  const tbody = document.createElement("tbody");
  for (const r of rows) {
    const tr = document.createElement("tr");
    for (const [key, label] of cols) {
      const td = document.createElement("td");
      td.dataset.label = label;   // shown beside the value when rows stack on phones
      td.textContent = cell(key, r[key]);
      tr.append(td);
    }
    tbody.append(tr);
  }
  table.append(thead, tbody);
}

async function load(path) {
  const res = await fetch(path, { cache: "no-store" });
  if (!res.ok) throw new Error(`${path} ${res.status}`);
  const data = await res.json();
  return Array.isArray(data) ? data : [];
}

let seq = 0, timer = null;

async function refresh() {
  const mine = ++seq;
  const err = $("error");
  try {
    const [claims, callbacks] = await Promise.all([load("/claims"), load("/callbacks")]);
    if (mine !== seq) return;   // a newer request started; drop this response
    renderTable($("claims"), CLAIM_COLS, claims, "No claims yet");
    renderTable($("callbacks"), CB_COLS, callbacks, "No callback requests yet");
    $("c-h-count").textContent = String(claims.length);
    $("b-h-count").textContent = String(callbacks.length);
    $("updated").textContent = `Last updated ${new Date().toLocaleTimeString()}`;
    err.hidden = true;
  } catch {
    if (mine !== seq) return;
    err.textContent = "Could not load data from the server. Will retry.";
    err.hidden = false;
  }
}

async function loop() {
  if (!document.hidden) await refresh();
  timer = setTimeout(loop, 5000);
}

$("refresh").addEventListener("click", refresh);
document.addEventListener("visibilitychange", () => { if (!document.hidden) refresh(); });
window.addEventListener("pagehide", () => { clearTimeout(timer); seq++; });
loop();
