import { CLAIM_STATE_TOPIC, TRANSCRIPTION_TOPIC, LIVEKIT_CLIENT_URL } from "./config.js";
import { buildPanel, applyClaimState, createTranscript, createSourceGate, setStatus, showError } from "./render.js";

const $ = (id) => document.getElementById(id);
const nameEl = $("name"), callBtn = $("call-btn"), muteBtn = $("mute-btn");
const audioBtn = $("audio-btn");
const callCap = $("call-cap"), muteCap = $("mute-cap");
const statusEl = $("status"), errorEl = $("error"), emptyEl = $("t-empty");
const captionEl = $("caption");
const CAPTION_IDLE = captionEl.textContent;
const panel = buildPanel($("claim"));
const transcript = createTranscript($("transcript"), $("t-live"));

// The two panels stay closed until there is something to show, then open once.
for (const [box, target] of [["conv-box", "transcript"], ["claim-box", "claim"]]) {
  new MutationObserver((_, seen) => { $(box).open = true; seen.disconnect(); })
    .observe($(target), { childList: true, subtree: true, attributes: true, characterData: true });
}

const mockMode = new URLSearchParams(location.search).get("mock");

const turn = (id, role, text, final) => {
  emptyEl.hidden = true;
  transcript.upsert(id, role, text, final);
  if (text && role !== "user") captionEl.textContent = text;   // David's current line
};
const sinks = { turn, state: (s) => applyClaimState(panel, s) };

let live = null;       // { room, LK, audioEls }
let stopMock = null;
let muted = false;

// The mic button shows state, not just an action: disabled outside a call,
// "Mic on" while live, "Muted" when muted (icon, colour, caption and aria-pressed agree).
function renderMute() {
  const text = muteBtn.disabled ? "Microphone" : muted ? "Muted" : "Mic on";
  muteCap.textContent = text;
  muteBtn.title = muteBtn.disabled ? "" : muted ? "Unmute microphone" : "Mute microphone";
}

function setCallUi(active) {
  const label = active ? "End call" : mockMode ? "Start demo replay" : "Start call";
  callBtn.setAttribute("aria-label", label);   // the icon button has no text; the caption is visual only
  callCap.textContent = label;
  callBtn.classList.toggle("danger", active);
  muteBtn.disabled = true;   // enabled once connected
  renderMute();
  nameEl.disabled = active;
  document.body.classList.toggle("in-call", active);
  if (!active) captionEl.textContent = CAPTION_IDLE;
}

function setMuted(m) {
  muted = m;
  muteBtn.setAttribute("aria-pressed", String(m));
  renderMute();
}

let startSeq = 0;      // bumped by every start and every End; stale async work checks it
let connecting = false;

async function startLive() {
  const mine = ++startSeq;
  const stale = () => mine !== startSeq;
  connecting = true;
  showError(errorEl, "");
  setStatus(statusEl, "connecting");
  setCallUi(true);
  let LK;
  try {
    LK = await import(LIVEKIT_CLIENT_URL);
  } catch {
    return stale() || fail("Could not load the call library. Check your internet connection.");
  }
  if (stale()) return;
  let creds;
  try {
    const res = await fetch(`/token?name=${encodeURIComponent(nameEl.value.trim())}`);
    if (res.status === 429) return stale() || fail("Too many calls have been started. Please wait a few minutes and try again.");
    if (!res.ok) throw new Error(String(res.status));
    creds = await res.json();
    const note = document.getElementById("rec-note");
    if (note) note.hidden = creds.record_calls === false;   // shown only when the server saves the text
  } catch {
    return stale() || fail("Could not get a call token from the server. Is the API running?");
  }
  if (stale()) return;
  const room = new LK.Room({ adaptiveStream: true, dynacast: true });
  live = { room, LK, audioEls: new Set(), gate: createSourceGate(), ready: false };
  wireRoom(room, LK);
  try {
    await room.connect(creds.url, creds.token);
  } catch {
    return stale() || fail("Could not connect to the call server.");
  }
  if (stale()) { room.disconnect().catch(() => {}); return; }
  room.startAudio().catch(() => {});
  try {
    await room.localParticipant.setMicrophoneEnabled(true);
  } catch {
    return stale() || fail("Microphone access was denied or unavailable. Allow the microphone and try again.");
  }
  if (stale()) { room.disconnect().catch(() => {}); return; }
  connecting = false;
  live.ready = true;
  muteBtn.disabled = false;
  renderMute();
  setStatus(statusEl, "connected");
}

function wireRoom(room, LK) {
  const E = LK.RoomEvent;
  room.on(E.TrackSubscribed, (track) => {
    if (track.kind !== LK.Track.Kind.Audio) return;
    const a = track.attach();
    a.autoplay = true;
    $("audio-sink").append(a);
    live?.audioEls.add(a);
  });
  room.on(E.TrackUnsubscribed, (track) => {
    track.detach().forEach((n) => { n.remove(); live?.audioEls.delete(n); });
  });
  room.on(E.ActiveSpeakersChanged, (speakers) => {
    if (!live || !live.ready) return;
    const david = speakers.some((p) => p !== room.localParticipant);
    setStatus(statusEl, david ? "speaking" : "connected");
  });
  room.on(E.DataReceived, (payload, _p, _k, topic) => {
    if (topic !== CLAIM_STATE_TOPIC) return;
    let msg;
    try { msg = JSON.parse(new TextDecoder("utf-8").decode(payload)); } catch { return; }
    if (msg && msg.type === "claim_state") applyClaimState(panel, msg);
  });
  room.on(E.AudioPlaybackStatusChanged, () => {
    audioBtn.hidden = room.canPlaybackAudio;
  });
  room.on(E.MediaDevicesError, () =>
    showError(errorEl, "There is a problem with your microphone. Check permissions and devices."));
  room.on(E.Disconnected, () => {
    if (!live) return;
    cleanup();
    setStatus(statusEl, "ended");
    showError(errorEl, "The call was disconnected.");
  });

  // Current agents send transcripts as text streams.
  room.registerTextStreamHandler(TRANSCRIPTION_TOPIC, (reader, info) => {
    if (live && live.gate.noteStream()) transcript.removeWhere("legacy-");
    handleTranscriptStream(room, reader, info).catch(() => {});
  });
  // Older agents / SDK path.
  if (E.TranscriptionReceived) {
    room.on(E.TranscriptionReceived, (segments, participant) => {
      const role = participant && participant.identity === room.localParticipant.identity ? "user" : "david";
      // Ignored once text streams are in use (see createSourceGate): else every line doubles.
      if (!live || !live.gate.allowLegacy()) return;
      for (const s of segments || []) turn(`legacy-${s.id}`, role, s.text, !!s.final);
    });
  }
}

async function handleTranscriptStream(room, reader, info) {
  const attrs = (reader.info && reader.info.attributes) || {};
  const segId = attrs["lk.segment_id"] || reader.info.id;
  const trackId = attrs["lk.transcribed_track_id"];
  const mine = [...room.localParticipant.trackPublications.values()].some((p) => p.trackSid === trackId);
  const role = mine || info.identity === room.localParticipant.identity ? "user" : "david";
  let text = "";
  for await (const chunk of reader) {   // each iteration yields one chunk (a delta)
    text += chunk;
    turn(segId, role, text, false);
  }
  const finalAttrs = (reader.info && reader.info.attributes) || attrs;
  turn(segId, role, text, finalAttrs["lk.transcription_final"] !== "false");
}

function cleanup() {
  if (!live) return;
  const { room, audioEls } = live;
  live = null;
  audioEls.forEach((n) => n.remove());
  try { room.unregisterTextStreamHandler(TRANSCRIPTION_TOPIC); } catch { /* ignore */ }
  try { room.removeAllListeners(); } catch { /* ignore */ }
  room.disconnect().catch(() => {});
  audioBtn.hidden = true;
  setMuted(false);
  setCallUi(false);
}

function fail(message) {
  connecting = false;
  cleanup();
  setCallUi(false);
  setStatus(statusEl, "error");
  showError(errorEl, message);
}

function startMock() {
  const mine = ++startSeq;
  showError(errorEl, "");
  transcript.clear();
  emptyEl.hidden = true;
  setStatus(statusEl, "connected");
  setCallUi(true);
  import("./mock.js").then(({ playMock }) => {
    if (mine !== startSeq) return;
    stopMock = playMock(mockMode, { ...sinks, done: () => { stopMock = null; endCall(); } },
      Number(new URLSearchParams(location.search).get("speed")) || 1);
  }).catch(() => {
    if (mine !== startSeq) return;
    setCallUi(false);
    setStatus(statusEl, "error");
    showError(errorEl, "Could not load the demo replay.");
  });
}

function endCall() {
  startSeq++;                    // cancels any start still awaiting import/token/connect
  const wasConnecting = connecting;
  connecting = false;
  if (stopMock) { stopMock(); stopMock = null; }
  cleanup();
  setCallUi(false);
  showError(errorEl, "");
  setStatus(statusEl, wasConnecting ? "idle" : "ended");
}

callBtn.addEventListener("click", () => {
  const active = callBtn.classList.contains("danger");
  if (active) return endCall();
  if (mockMode) return startMock();
  startLive();
});

muteBtn.addEventListener("click", async () => {
  if (!live) return;
  const next = !muted;
  try {
    await live.room.localParticipant.setMicrophoneEnabled(!next);
    setMuted(next);
  } catch {
    showError(errorEl, "Could not change the microphone state.");
  }
});

audioBtn.addEventListener("click", () => {
  live?.room.startAudio().then(() => { audioBtn.hidden = true; }).catch(() => {});
});

window.addEventListener("pagehide", () => { startSeq++; cleanup(); });

if (mockMode) {
  $("mock-note").hidden = false;
  setCallUi(false);
}

if (mockMode && new URLSearchParams(location.search).get("autostart") === "1") startMock();
