import { games } from "./catalog.js";
import { eventAge, receiptLabel } from "./activity.js";
import { CabinetStream } from "./live-stream.js";
import {
  ReplayTimelineController,
  formatEventSummary,
  formatModeBadge,
} from "./replay-timeline.js";
const $ = (id) => document.getElementById(id);
const residents = {
  moss: { name: "Moss", x: 731, cabinet: "03" },
  june: { name: "June", x: 600, cabinet: "02" },
  kit: { name: "Kit", x: 860, cabinet: "04" },
};
let selected = "moss",
  seen = new Set();
const lastSpeech = {};
const latestReceipts = {};
const seenPeerSpeech = new Set();
const gameCabinets = Object.fromEntries(games.map(g => [g.id,g]));
// Screens are mapped to actual cabinet glass; empty machines show a labeled boot preview.
const svgNS="http://www.w3.org/2000/svg";
for (const game of games) {
  const node=document.createElementNS(svgNS,"g");
  node.id="cab-"+game.id; node.setAttribute("role","button");node.setAttribute("tabindex","0");
  node.setAttribute("aria-label",`Cabinet ${game.number}: ${game.title}`);
  const screen=document.createElementNS(svgNS,"image");screen.id="screen-"+game.id;
  for(const [k,v] of Object.entries({width:160,height:144,transform:`matrix(${game.matrix.join(" ")})`,href:`/arcade/assets/games/${game.id}.png`,preserveAspectRatio:"none"}))screen.setAttribute(k,v);
  node.append(screen);
  const title=document.createElementNS(svgNS,"title");title.textContent=game.title;node.append(title);
  $("cabinets").append(node);
  const button=document.createElement("button");button.dataset.game=game.id;
  const number=document.createElement("small");number.textContent=game.number+" / "+game.genre;
  const name=document.createElement("strong");name.textContent=game.title;
  const availability=document.createElement("span");availability.id="occupancy-"+game.id;availability.textContent="Checking cabinet…";
  button.append(number,name,availability);button.addEventListener("click",()=>inspectCabinet(game.id));$("catalog-grid").append(button);
}
let inspectedGame;
function occupantOf(gameId){return Object.keys(states).find(r=>states[r].game_id===gameId && states[r].world.location==="cabinet");}
function inspectCabinet(id){
 const game=gameCabinets[id];inspectedGame=game;
 $("cabinet-title").textContent=game.title;$("cabinet-number").textContent=`CABINET ${game.number} / ${game.genre}`;
 $("cabinet-preview").src=`/arcade/assets/games/${id}.png`;
 $("cabinet-manual").textContent=game.manual;
 $("cabinet-credit").textContent=`${game.credit} · ${game.license}`;
 $("cabinet-source").href=game.upstream;
 const occupant=occupantOf(id);$("cabinet-availability").textContent=occupant?`${residents[occupant].name} is at this cabinet.`:"Available for any resident.";
 $("invite-game").textContent=occupant?`Watch ${residents[occupant].name}`:`Ask ${residents[selected].name} to try it`;
 $("cabinet-dialog").showModal();
}
$("close-cabinet").addEventListener("click",()=>$("cabinet-dialog").close());
$("invite-game").addEventListener("click",()=>{
 const game=inspectedGame,occupant=occupantOf(game.id);$("cabinet-dialog").close();
 if(occupant){select(occupant);approach();}
 else {$("message").value=`Would you like to try ${game.title} at cabinet ${game.number}? What would your approach be?`;}
 $("watch").scrollIntoView({block:"nearest",behavior:"instant"});$("message").focus();
});

const states = {},
  frames = {},
  connections = {},
  streams = {};
let replayBlobUrl = null;
const url = (route, id = selected) =>
  "/arcade" + route + "?resident=" + encodeURIComponent(id);

function setReplayScreenBlob(pngBytes) {
  if (!pngBytes || !pngBytes.byteLength) return;
  const next = URL.createObjectURL(new Blob([pngBytes], { type: "image/png" }));
  const prev = replayBlobUrl;
  replayBlobUrl = next;
  $("large-screen").src = next;
  if (prev) setTimeout(() => URL.revokeObjectURL(prev), 500);
}

const replay = new ReplayTimelineController({
  onUpdate: (view) => renderReplayUI(view),
  onStreamFrame: (meta, png) => {
    setReplayScreenBlob(png);
    $("large-screen").alt =
      `Replay event #${meta.event_id} for ${residents[meta.resident_id]?.name || meta.resident_id}; frame ${meta.game_frame}.`;
  },
});

function renderReplayUI(view) {
  const badgeInfo = formatModeBadge(view.mode);
  const badge = $("stream-mode-badge");
  const frameWrap = document.querySelector(".screen-frame");
  badge.textContent = badgeInfo.label;
  badge.dataset.mode = badgeInfo.mode;
  if (frameWrap) frameWrap.dataset.mode = badgeInfo.mode;
  $("mode-live").setAttribute("aria-pressed", String(view.mode === "live"));
  $("mode-replay").setAttribute("aria-pressed", String(view.mode === "replay"));
  $("replay-panel").hidden = view.mode !== "replay";

  if (view.mode !== "replay") {
    displayFrame(selected);
    return;
  }

  const scrubber = $("timeline-scrubber");
  const empty = view.empty;
  scrubber.disabled = empty;
  $("replay-prev").disabled = empty || view.currentEventId <= (view.timeline?.min_event_id || 1);
  $("replay-next").disabled = empty || view.currentEventId >= (view.timeline?.max_event_id || 1);
  $("replay-play").disabled = empty;
  $("replay-speed").disabled = empty;
  $("replay-play").textContent = view.playing ? "Pause" : "Play";
  $("replay-speed").value = view.speed;

  if (empty) {
    scrubber.min = "0";
    scrubber.max = "0";
    scrubber.value = "0";
    $("sequence").textContent = "REPLAY · #0/0 · SEQ 0";
    $("inspector-event").textContent = "No events";
    $("inspector-seq").textContent = "—";
    $("inspector-game").textContent = "—";
    $("inspector-frame").textContent = "—";
    $("inspector-location").textContent = "—";
    $("inspector-kind").textContent = "—";
    $("inspector-detail").textContent = view.error || "Journal is empty.";
    $("inspector-integrity").textContent = view.timeline?.chain_verified ? "Verified" : "Unverified";
    return;
  }

  scrubber.min = String(view.timeline.min_event_id || 1);
  scrubber.max = String(view.timeline.max_event_id || 1);
  scrubber.value = String(view.currentEventId || 1);
  $("sequence").textContent = view.sequenceLabel;

  const snap = view.snapshot;
  if (snap) {
    $("inspector-event").textContent = `#${snap.event_id} / ${view.timeline.total_events}`;
    $("inspector-seq").textContent = String(snap.seq);
    $("inspector-game").textContent = String(snap.game_title || snap.game_id || "—");
    $("inspector-frame").textContent = String(snap.game_frame);
    $("inspector-location").textContent = String(snap.location || "—");
    $("inspector-kind").textContent = String(snap.event?.kind || "—");
    $("inspector-detail").textContent = formatEventSummary(snap.event);
    $("inspector-integrity").textContent = snap.chain_verified
      ? `Verified (${String(snap.entry_hash || "").slice(0, 8)})`
      : "Tamper detected";
    if (!view.playing && snap.has_frame && snap.frame_url) {
      $("large-screen").src = snap.frame_url;
      $("large-screen").alt =
        `Replay event #${snap.event_id} for ${residents[selected]?.name || selected}; frame ${snap.game_frame}.`;
    }
  } else if (view.error) {
    $("inspector-detail").textContent = view.error;
  }
}

$("mode-live").addEventListener("click", () => replay.returnToLive());
$("mode-replay").addEventListener("click", () => void replay.enterReplay(selected));
$("replay-return-live").addEventListener("click", () => replay.returnToLive());
$("replay-prev").addEventListener("click", () => void replay.step(-1));
$("replay-next").addEventListener("click", () => void replay.step(1));
$("replay-play").addEventListener("click", () => replay.togglePlay());
$("replay-speed").addEventListener("change", (e) => replay.setSpeed(e.target.value));
$("timeline-scrubber").addEventListener("input", (e) => {
  void replay.scrubTo(Number(e.target.value));
});

function displayFrame(id) {
  if (replay.mode === "replay") return;
  if (id !== selected || !frames[id]) return;
  const { url: src, meta } = frames[id];
  $("large-screen").src = src;
  $("large-screen").dataset.resident = id;
  $("large-screen").dataset.sequence = String(meta.frame_id);
  $("large-screen").alt =
    `${residents[id].name}'s actual game frame ${meta.game_frame}; ${meta.phase}.`;
  $("sequence").textContent = meta.continuous
    ? states[id]?.controller_active && !states[id]?.paused && states[id]?.world.location === "cabinet" && !states[id]?.unavailable
      ? "LIVE"
      : "PAUSED"
    : meta.phase === "running" ||
        (meta.continuous &&
          states[id]?.controller_active &&
          !states[id]?.paused)
      ? "LIVE"
      : meta.phase === "recovered"
        ? "SAVE RESTORED"
        : "LIVE · HOLDING";
}
for (const id of Object.keys(residents)) {
  streams[id] = new CabinetStream(
    (meta, blob) => {
      if (
        meta.phase === "running" && frames[id] &&
        (document.hidden ||
          matchMedia("(prefers-reduced-motion: reduce)").matches)
      )
        return;
      const next = URL.createObjectURL(blob),
        previous = frames[id]?.url;
      frames[id] = { url: next, meta };
      const cabinet = gameCabinets[meta.game_id];
      if (cabinet && (!states[id] || states[id].world.location === "cabinet")) {
        $("screen-" + cabinet.id).setAttribute("href", next);
        $("screen-" + cabinet.id).dataset.resident = id;
      }
      if (cabinet)
        $("screen-" + cabinet.id).dataset.sequence = String(meta.frame_id);
      displayFrame(id);
      if (previous) setTimeout(() => URL.revokeObjectURL(previous), 500);
    },
    (status) => {
      connections[id] = status === "connected";
      const count = Object.values(connections).filter(Boolean).length;
      $("connection").textContent = `${count}/3 STREAMS CONNECTED`;
    },
  );
  streams[id].connect(id);
}
window.addEventListener("pagehide", () => {
  replay.returnToLive();
  Object.values(streams).forEach((s) => s.close());
});
window.addEventListener("pageshow", (e) => {
  if (e.persisted) for (const [id, s] of Object.entries(streams)) s.connect(id);
});
function select(id) {
  if (!residents[id]) return;
  if (selected !== id) {
    selected = id;
    replay.onResidentChanged(id);
    seen = new Set();
    $("messages").replaceChildren();
    $("message").value = "";
    $("receipt").textContent = "";
    $("large-screen").src = url("/api/frame", id);
    $("sequence").textContent = "Waiting for frame";
  }
  const name = residents[id].name;
  $("resident-name").textContent = name;
  $("resident-avatar").textContent = name[0];
  $("watch").setAttribute("aria-label", name + "'s cabinet");
  $("message-label").textContent = "A message for " + name;
  $("approach").textContent = "Approach " + name + " ↗";
  $("message").placeholder = "How is your game going?";
  for (const button of document.querySelectorAll("button[data-resident]"))
    button.setAttribute("aria-pressed", String(button.dataset.resident === id));
  displayFrame(id);
  render();
}
window.addEventListener("arcade:select", (e) => select(e.detail));
for (const button of document.querySelectorAll("button[data-resident]"))
  button.addEventListener("click", () => select(button.dataset.resident));
function render() {
  const state = states[selected],
    resident = residents[selected];
  if (!state) {
    $("game-title").textContent = "Connecting…";
    $("activity").textContent = "CONNECTING";
    $("play-note").textContent = "Waiting for this resident's state.";
    $("last-action").textContent = "";
    $("location").textContent = "";
    return;
  }
  displayFrame(selected);
  const active = state.controller_active && !state.paused;
  const location = state.world.location;
  $("game-title").textContent = state.game;
  $("location").textContent =
    location === "cabinet"
      ? "Cabinet " + (gameCabinets[state.game_id]?.number || "—")
      : location === "lounge"
        ? "In the lounge"
        : "At the noticeboard";
  $("activity").textContent = state.unavailable
    ? "OFFLINE"
    : active
      ? "TURN ACTIVE"
      : "PAUSED";
  $("play-note").textContent = state.unavailable
    ? "Connection lost. Last received frame remains visible; activity is unknown."
    : !active
      ? state.work_budget?.remaining === 0
        ? "Resting: today’s shared work allowance is reserved. Games and memories are saved."
        : state.lifecycle?.status === "provider_limit"
          ? "Waiting for provider capacity. The supervisor will retry automatically; the game is saved."
          : state.lifecycle?.status?.endsWith("error")
            ? "Recovering from a runtime interruption. The supervisor will retry automatically."
            : "Between turns. Residents wake more often while visitors are here and keep a slow heartbeat when the room is quiet. Games are saved."
      : location === "cabinet"
        ? state.clock_mode === "continuous"
          ? `The game keeps running while ${resident.name} decides. Inputs are bounded and release between commands.`
          : `The game clock holds while ${resident.name} decides.`
        : `${resident.name} is away from the cabinet; the game is paused.`;
  const a = state.last_action,
    symbols = {
      up: "↑",
      down: "↓",
      left: "←",
      right: "→",
      a: "A",
      b: "B",
      start: "START",
      select: "SELECT",
    };
  $("last-action").textContent = a
    ? `Last input: ${a.buttons.map((b) => symbols[b]).join(" + ") || "wait"} · ${a.frames} frames · ${Math.floor(eventAge(state, a.at))}s ago`
    : "No game inputs yet.";
  $("model").textContent = state.resident.model
    ? `${state.resident.model} · ${state.resident.effort || "unknown effort"} · ${state.resident.service_tier_requested ? `${state.resident.service_tier_requested} tier` : "ACP adapter"}`
    : "No player session yet";
  const latestReceipt = latestReceipts[selected];
  if (latestReceipt && !pending[selected]) {
    const message = state.messages.find(m => m.id === latestReceipt.id && m.kind === "visitor");
    if (message?.delivery) latestReceipt.status = message.delivery;
    $("receipt").textContent = `Message ${latestReceipt.id} for ${resident.name}. ${receiptLabel(latestReceipt.status)}`;
  }
  const transcript = $("messages"),
    follow =
      seen.size === 0 ||
      transcript.scrollHeight - transcript.scrollTop - transcript.clientHeight <
        40;
  let appended = false;
  const messages = [
    ...state.messages,
    ...(state.peer_speech || []).map((m) => ({
      id: "peer-" + m.id,
      speaker: residents[m.sender].name + " → " + residents[m.recipient].name,
      text: m.text,
      at: m.at,
      kind: "peer",
    })),
  ]
    .sort((a, b) => a.at - b.at)
    .slice(-30);
  for (const m of messages) {
    const label =
      {
        pending: "Awaiting response",
        answered: "Answered",
        dismissed: "Closed without a reply",
      }[m.delivery] || "";
    const existing = $("delivery-" + m.id);
    if (existing) existing.textContent = label;
    if (seen.has(m.id)) continue;
    seen.add(m.id);
    appended = true;
    const li = document.createElement("li"),
      name = document.createElement("strong");
    name.textContent = m.speaker;
    li.append(name, document.createTextNode(m.text));
    if (m.kind === "visitor") {
      const delivery = document.createElement("small");
      delivery.id = "delivery-" + m.id;
      delivery.className = "delivery";
      delivery.textContent = label;
      li.append(delivery);
    }
    transcript.append(li);
  }
  while (transcript.children.length > 30) transcript.firstChild.remove();
  $("empty-chat").hidden = seen.size > 0;
  if (appended && follow) transcript.scrollTop = transcript.scrollHeight;
}
async function update() {
  await Promise.all(
    Object.keys(residents).map(async (id) => {
      try {
        const response = await fetch(url("/api/state", id), {
          cache: "no-store",
          signal: AbortSignal.timeout(5000),
        });
        if (!response.ok) throw Error("Unavailable");
        states[id] = await response.json();
        states[id].received_at = performance.now();
        for (const speech of states[id].peer_speech || []) {
          if (seenPeerSpeech.has(speech.id)) continue;
          seenPeerSpeech.add(speech.id);
          if (eventAge(states[id], speech.at) < 30)
            window.dispatchEvent(
              new CustomEvent("arcade:speech", {
                detail: { id: speech.sender, text: speech.text },
              }),
            );
        }
        if (seenPeerSpeech.size > 500)
          seenPeerSpeech.delete(seenPeerSpeech.values().next().value);
        const speech = states[id].messages
          .filter((m) => m.kind === "agent")
          .at(-1);
        if (speech && speech.id !== lastSpeech[id]) {
          lastSpeech[id] = speech.id;
          if (eventAge(states[id], speech.at) < 30)
            window.dispatchEvent(
              new CustomEvent("arcade:speech", {
                detail: { id, text: speech.text },
              }),
            );
        }
        const location = states[id].world.location;
        const point = {
          cabinet: {
            x: gameCabinets[states[id].game_id]?.x || residents[id].x,
            y: gameCabinets[states[id].game_id]?.y || 374,
          },
          lounge: { x: 456, y: 690 + Object.keys(residents).indexOf(id) * 40 },
          noticeboard: {
            x: 1080,
            y: 378 + Object.keys(residents).indexOf(id) * 45,
          },
        }[location];
        window.dispatchEvent(
          new CustomEvent("arcade:resident-go", {
            detail: {
              id,
              destination: location + ":" + states[id].game_id,
              point,
            },
          }),
        );
      } catch {
        if (states[id]) states[id].unavailable = true;
      }
    }),
  );
  for (const game of games) {
    const occupant=occupantOf(game.id),screen=$("screen-"+game.id);
    $("occupancy-"+game.id).textContent=occupant?residents[occupant].name+" · "+(states[occupant].controller_active&&!states[occupant].paused?"Playing":"Paused"):"Available";
    $("cab-"+game.id).setAttribute("aria-label",`${game.title}: ${occupant?residents[occupant].name:"available"}`);
    if (!occupant) {screen.setAttribute("href",`/arcade/assets/games/${game.id}.png`);delete screen.dataset.resident;}
    else if(frames[occupant]?.meta.game_id===game.id) screen.setAttribute("href",frames[occupant].url);
  }
  render();
  setTimeout(update, document.hidden ? 5000 : 1000);
}
function approach() {
  const id = selected,
    location = states[id]?.world.location || "cabinet";
  const target = {
    cabinet: {
      x: gameCabinets[states[id]?.game_id]?.x || residents[id].x,
      y: (gameCabinets[states[id]?.game_id]?.y || 374) + 28,
    },
    lounge: { x: 456, y: 730 },
    noticeboard: { x: 1080, y: 420 },
  }[location];
  window.dispatchEvent(
    new CustomEvent("arcade:visitor-go", { detail: target }),
  );
}
$("approach").addEventListener("click", approach);
function watchCabinet(id) {
  const occupant = Object.keys(states).find(
    (r) =>
      gameCabinets[states[r].game_id]?.id === id &&
      states[r].world.location === "cabinet",
  );
  if (occupant) {
    select(occupant);
    approach();
  } else {
    const cabinet = Object.values(gameCabinets).find((c) => c.id === id);
    window.dispatchEvent(
      new CustomEvent("arcade:visitor-go", {
        detail: { x: cabinet.x, y: cabinet.y + 28 },
      }),
    );
    $("walk-status").textContent =
      "This cabinet is available. No resident is playing it right now.";
    inspectCabinet(cabinet.id);
  }
}
for (const id of Object.keys(gameCabinets)) {
  $("cab-" + id).addEventListener("click", () => watchCabinet(id));
  $("cab-" + id).addEventListener("keydown", (e) => {
    if (e.key === "Enter" || e.key === " ") {
      e.preventDefault();
      e.stopPropagation();
      watchCabinet(id);
    }
  });
}
$("visit-lounge").addEventListener("click", () =>
  window.dispatchEvent(
    new CustomEvent("arcade:visitor-go", { detail: { x: 456, y: 730 } }),
  ),
);
const pending = {};
for (const id of Object.keys(residents)) {
  try {
    pending[id] = JSON.parse(
      sessionStorage.getItem("after-hours-pending-" + id) || "null",
    );
  } catch {}
}
$("chat-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const id = selected,
    text = $("message").value.trim();
  if (!text) return;
  $("send").disabled = true;
  try {
    if (!states[id] || states[id].unavailable)
      throw Error("Reconnect before sending.");
    if (!pending[id] || pending[id].text !== text)
      pending[id] = { request_id: crypto.randomUUID(), text };
    try {
      sessionStorage.setItem(
        "after-hours-pending-" + id,
        JSON.stringify(pending[id]),
      );
    } catch {}
    const response = await fetch(url("/api/messages", id), {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(pending[id]),
      signal: AbortSignal.timeout(5000),
    });
    if (!response.ok)
      throw Error(
        response.status === 429
          ? "Please wait ten seconds before sending again."
          : "Message could not be recorded.",
      );
    const receipt = await response.json();
    latestReceipts[id] = receipt;
    window.dispatchEvent(
      new CustomEvent("arcade:speech", { detail: { id: "visitor", text } }),
    );
    pending[id] = null;
    try {
      sessionStorage.removeItem("after-hours-pending-" + id);
    } catch {}
    if (selected === id) {
      $("message").value = "";
      $("receipt").textContent =
        `Message ${receipt.id} recorded for ${residents[id].name}. ${receipt.status === "pending" ? "Waiting for a response." : receipt.status}`;
    }
  } catch (error) {
    if (selected === id) $("receipt").textContent = error.message;
  } finally {
    $("send").disabled = false;
  }
});
select("moss");
update();
