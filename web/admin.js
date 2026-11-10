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

function cell(v) {
  if (v === null || v === undefined || v === "") return "-";
  if (v === true) return "Yes";
  if (v === false) return "No";
  if (typeof v === "object") return "";
  return String(v).replace(/_/g, " ");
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
    for (const [key] of cols) {
      const td = document.createElement("td");
      td.textContent = cell(r[key]);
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

async function refresh() {
  const err = $("error");
  try {
    const [claims, callbacks] = await Promise.all([load("/claims"), load("/callbacks")]);
    renderTable($("claims"), CLAIM_COLS, claims, "No claims yet");
    renderTable($("callbacks"), CB_COLS, callbacks, "No callback requests yet");
    $("updated").textContent = `Last updated ${new Date().toLocaleTimeString()}`;
    err.hidden = true;
  } catch {
    err.textContent = "Could not load data from the server. Will retry.";
    err.hidden = false;
  }
}

$("refresh").addEventListener("click", refresh);
refresh();
setInterval(refresh, 5000);
