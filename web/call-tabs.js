// Tab bar and the content tabs of one call (Transcripts, Messages, Structured Outputs), plus
// the small builders the other tabs share. createElement / textContent only: what a caller said
// is untrusted text and is never parsed as HTML.
import { el, fmtNum } from "./dashboard-render.js";
import { TABS, fieldLabel, fmtOffset, routeHash, structuredRows } from "./calls-logic.js";

export const section = (title, ...body) => el("section", { class: "cd-section" }, el("h3", { text: title }), ...body);
export const note = (text) => el("p", { class: "note", text });

export function tile(label, value, sub) {
  return el("div", { class: "tile" }, el("p", { class: "tile-label", text: label }), el("p", { class: "tile-value", text: value }),
    sub ? el("p", { class: "tile-note", text: sub }) : null);
}

export function table(caption, headers, rows) {
  const t = el("table", { class: "data-table" }, el("caption", { class: "sr-only", text: caption }));
  t.append(el("thead", {}, el("tr", {}, headers.map((h) => el("th", { scope: "col", text: h })))));
  t.append(el("tbody", {}, rows.map((r) => el("tr", {}, r.map((c) => el("td", {}, c))))));
  return el("div", { class: "table-wrap" }, t);
}

/** Links (not buttons) so the selected tab lives in the URL and survives the 10 s refresh. */
export function renderTabBar(callId, selected) {
  return el("nav", { class: "cd-tabs", role: "tablist", "aria-label": "Call details" },
    TABS.map((t) => el("a", {
      class: "cd-tab", role: "tab", href: routeHash("calls", callId, t.key), text: t.label,
      "aria-selected": t.key === selected ? "true" : "false",
    })));
}

const notRecorded = () => el("p", { class: "empty", text: "Not recorded for this call." });
const noContent = () => el("p", { class: "empty", text: "Conversation content could not be loaded." });

const ROLE_NAME = { user: "Caller", assistant: "David", tool: "Tool", system: "System" };

/** Chat bubbles for the spoken conversation (tool calls and results live under Messages). */
export function transcriptTab(content) {
  if (!content) return section("Transcripts", noContent());
  const spoken = content.messages.filter((m) => m.kind === "message" && (m.role === "user" || m.role === "assistant"));
  if (!spoken.length) return section("Transcripts", notRecorded());
  return section("Transcripts", el("ol", { class: "chat" }, spoken.map((m) =>
    el("li", { class: `bubble bubble-${m.role}` },
      el("span", { class: "bubble-who" }, el("strong", { text: ROLE_NAME[m.role] }), el("span", { class: "muted", text: ` ${fmtOffset(m.t_offset_s)}` })),
      el("p", { class: "bubble-text", text: m.text })))));
}

function messageBody(m) {
  if (m.kind === "tool_call") return el("p", { class: "msg-text mono", text: `${m.text}(${(m.data && m.data.arguments) || ""})` });
  if (m.kind === "tool_result") return el("p", { class: "msg-text mono", text: `${m.data && m.data.is_error ? "error: " : ""}${m.text}` });
  return el("p", { class: "msg-text", text: m.text });
}

/** Every item the model saw, in order, including tool calls and their results. */
export function messagesTab(content) {
  if (!content) return section("Messages", noContent());
  if (!content.messages.length) return section("Messages", notRecorded());
  return section("Messages", note(`${fmtNum(content.messages.length)} items in the order the model received them.`),
    el("ol", { class: "msgs" }, content.messages.map((m) =>
      el("li", { class: `msg msg-${m.kind}` },
        el("span", { class: "msg-head" }, el("strong", { text: m.kind === "message" ? (ROLE_NAME[m.role] || m.role) : m.kind.replace("_", " ") }),
          el("span", { class: "muted", text: ` ${fmtOffset(m.t_offset_s)}` })),
        messageBody(m)))));
}

const STATUS_TEXT = { recorded: "Captured", failed: "Failed", not_captured: "Not captured" };

/** The claim fields with the values the caller gave (latest wins) and their status. */
export function structuredTab(d, content) {
  const rows = structuredRows(d.fields, content && content.fields);
  const body = rows.map((r) => [fieldLabel(r.field),
    r.value === null ? el("span", { class: "muted", text: content ? "—" : "not loaded" }) : el("span", { text: r.value }),
    el("span", { class: `fs fs-${r.status}`, text: STATUS_TEXT[r.status] || r.status })]);
  return section("Structured Outputs",
    note("The claim details David recorded, as the caller said them."),
    table("Claim fields with the values recorded", ["Field", "Value", "Status"], body));
}
