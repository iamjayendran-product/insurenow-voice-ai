import { CLAIM_STATE_TOPIC, TRANSCRIPTION_TOPIC, LIVEKIT_CLIENT_URL } from "./config.js";
import { buildPanel, applyClaimState, createTranscript, setStatus, showError } from "./render.js";

const $ = (id) => document.getElementById(id);
const nameEl = $("name"), callBtn = $("call-btn"), muteBtn = $("mute-btn");
const statusEl = $("status"), errorEl = $("error"), emptyEl = $("t-empty");
const panel = buildPanel($("claim"));
const transcript = createTranscript($("transcript"));

const mockMode = new URLSearchParams(location.search).get("mock");

const turn = (id, role, text, final) => {
  emptyEl.hidden = true;
  transcript.upsert(id, role, text, final);
};
const sinks = { turn, state: (s) => applyClaimState(panel, s) };

let live = null;       // { room, LK, audioEls }
let stopMock = null;
let muted = false;

function setCallUi(active) {
  callBtn.textContent = active ? "End call" : mockMode ? "Start demo replay" : "Start call";
  callBtn.classList.toggle("danger", active);
  muteBtn.disabled = !active || !!mockMode;
  nameEl.disabled = active;
}

function setMuted(m) {
  muted = m;
  muteBtn.setAttribute("aria-pressed", String(m));
  muteBtn.textContent = m ? "Unmute" : "Mute";
}

async function startLive() {
  showError(errorEl, "");
  setStatus(statusEl, "connecting");
  setCallUi(true);
  let LK;
  try {
    LK = await import(LIVEKIT_CLIENT_URL);
  } catch {
    return fail("Could not load the call library. Check your internet connection.");
  }
  let creds;
  try {
    const res = await fetch(`/token?name=${encodeURIComponent(nameEl.value.trim())}`);
    if (!res.ok) throw new Error(String(res.status));
    creds = await res.json();
  } catch {
    return fail("Could not get a call token from the server. Is the API running?");
  }
  const room = new LK.Room({ adaptiveStream: true, dynacast: true });
  live = { room, LK, audioEls: new Set(), segs: new Map() };
  wireRoom(room, LK);
  try {
    await room.connect(creds.url, creds.token);
  } catch {
    return fail("Could not connect to the call server.");
  }
  try {
    await room.localParticipant.setMicrophoneEnabled(true);
  } catch {
    return fail("Microphone access was denied or unavailable. Allow the microphone and try again.");
  }
  if (!live) return;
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
    if (!live) return;
    const arun = speakers.some((p) => p !== room.localParticipant);
    setStatus(statusEl, arun ? "speaking" : "connected");
  });
  room.on(E.DataReceived, (payload, _p, _k, topic) => {
    if (topic !== CLAIM_STATE_TOPIC) return;
    let msg;
    try { msg = JSON.parse(new TextDecoder("utf-8").decode(payload)); } catch { return; }
    if (msg && msg.type === "claim_state") applyClaimState(panel, msg);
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
    handleTranscriptStream(room, reader, info).catch(() => {});
  });
  // Older agents / SDK path.
  if (E.TranscriptionReceived) {
    room.on(E.TranscriptionReceived, (segments, participant) => {
      const role = participant && participant.identity === room.localParticipant.identity ? "user" : "arun";
      for (const s of segments || []) turn(`legacy-${s.id}`, role, s.text, !!s.final);
    });
  }
}

async function handleTranscriptStream(room, reader, info) {
  const attrs = (reader.info && reader.info.attributes) || {};
  const segId = attrs["lk.segment_id"] || reader.info.id;
  const trackId = attrs["lk.transcribed_track_id"];
  const mine = [...room.localParticipant.trackPublications.values()].some((p) => p.trackSid === trackId);
  const role = mine || info.identity === room.localParticipant.identity ? "user" : "arun";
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
  setMuted(false);
  setCallUi(false);
}

function fail(message) {
  cleanup();
  setCallUi(false);
  setStatus(statusEl, "error");
  showError(errorEl, message);
}

function startMock() {
  showError(errorEl, "");
  transcript.clear();
  emptyEl.hidden = true;
  setStatus(statusEl, "connected");
  setCallUi(true);
  import("./mock.js").then(({ playMock }) => {
    stopMock = playMock(mockMode, { ...sinks, done: () => { stopMock = null; endCall(); } },
      Number(new URLSearchParams(location.search).get("speed")) || 1);
  });
}

function endCall() {
  if (stopMock) { stopMock(); stopMock = null; }
  cleanup();
  setCallUi(false);
  setStatus(statusEl, "ended");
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

window.addEventListener("pagehide", () => cleanup());

if (mockMode) {
  $("mock-note").hidden = false;
  callBtn.textContent = "Start demo replay";
}

if (mockMode && new URLSearchParams(location.search).get("autostart") === "1") startMock();
