import { placeBubbles } from "./bubble-layout.js";
import { walkable, pathTo, followRoute } from "./navigation.js";
const room = document.getElementById("arcade-room"),
  visitor = document.getElementById("visitor"),
  status = document.getElementById("walk-status");
const keys = new Set();
const reducedMotion = matchMedia("(prefers-reduced-motion: reduce)");
let position = { x: 760, y: 870 },
  route = [],
  last = performance.now();
const actors = Object.fromEntries(
  [
    ["moss", 731],
    ["june", 600],
    ["kit", 860],
  ].map(([id, x]) => [
    id,
    { position: { x, y: 374 }, route: [], destination: null },
  ]),
);
window.addEventListener("arcade:resident-go", (event) => {
  const actor = actors[event.detail.id];
  if (!actor || actor.destination === event.detail.destination) return;
  actor.destination = event.detail.destination;
  actor.route = pathTo(actor.position, event.detail.point);
});
const bubbleTimers = new Map();
window.addEventListener("arcade:speech", (event) => {
  const { id, text } = event.detail;
  const actor = document.getElementById(
    id === "visitor" ? "visitor" : id + "-actor",
  );
  if (!actor) return;
  let bubble = actor.querySelector("foreignObject");
  if (!bubble) {
    bubble = document.createElementNS(
      "http://www.w3.org/2000/svg",
      "foreignObject",
    );
    for (const [key, value] of Object.entries({
      x: -145,
      y: -205,
      width: 290,
      height: 118,
    }))
      bubble.setAttribute(key, String(value));
    const content = document.createElement("div");
    content.className = "speech-bubble";
    bubble.append(content);
    actor.append(bubble);
  }
  const speaker = {visitor:"You",moss:"Moss",june:"June",kit:"Kit"}[id];
  const speech = `${speaker}: ${text}`;
  bubble.firstChild.textContent = speech.length > 120 ? speech.slice(0,117)+"…" : speech;
  bubble.setAttribute("aria-label", text);
  bubble.style.display = "block";
  clearTimeout(bubbleTimers.get(id));
  bubbleTimers.set(
    id,
    setTimeout(() => {
      bubble.style.display = "none";
    }, 14000),
  );
});
function layoutBubbles() {
  const visible=[];
  for (const id of ["visitor","moss","june","kit"]) {
    const el=document.getElementById(id === "visitor" ? id : id+"-actor");
    const bubble=el.querySelector("foreignObject");
    if (bubble && bubble.style.display !== "none") {
      const p=id === "visitor" ? position : actors[id].position;
      visible.push({id,x:p.x,y:p.y,bubble});
    }
  }
  for (const box of placeBubbles(visible)) {
    const actor=visible.find(a=>a.id===box.id);
    actor.bubble.setAttribute("x",String(box.x-actor.x));
    actor.bubble.setAttribute("y",String(box.y-actor.y));
  }
}
function draw() {
  visitor.style.transform = `translate(${position.x}px,${position.y}px)`;
  visitor.dataset.x = position.x.toFixed(1);
  visitor.dataset.y = position.y.toFixed(1);
}
function nearbyResident() {
  return Object.entries(actors)
    .map(([id, actor]) => ({
      id,
      distance: Math.hypot(
        position.x - actor.position.x,
        position.y - actor.position.y,
      ),
    }))
    .filter((p) => p.distance < 115)
    .sort((a, b) => a.distance - b.distance)[0]?.id;
}
function moveTo(point) {
  route = pathTo(position, point);
  room.focus({ preventScroll: true });
}
window.addEventListener("arcade:visitor-go", (event) => moveTo(event.detail));
room.addEventListener("keydown", (event) => {
  if (event.altKey || event.ctrlKey || event.metaKey) return;
  if (["ArrowUp", "ArrowDown", "ArrowLeft", "ArrowRight"].includes(event.key)) {
    event.preventDefault();
    route = [];
    keys.add(event.key);
  }
  if (event.key === "Enter") {
    event.preventDefault();
    const nearby = nearbyResident();
    if (nearby) {
      window.dispatchEvent(
        new CustomEvent("arcade:select", { detail: nearby }),
      );
      document.getElementById("message").focus();
      status.textContent = "Your message goes to the nearby resident’s inbox.";
    } else status.textContent = "Move closer to a resident to talk.";
  }
  if (event.key === "Escape") {
    keys.clear();
    room.blur();
  }
});
window.addEventListener("keyup", (event) => keys.delete(event.key));
window.addEventListener("blur", () => keys.clear());
room.addEventListener("focusout", () => keys.clear());
for (const button of document.querySelectorAll("[data-walk]")) {
  button.addEventListener("pointerdown", (event) => {
    event.preventDefault();
    button.setPointerCapture(event.pointerId);
    route = [];
    keys.add(button.dataset.walk);
  });
  for (const name of ["pointerup", "pointercancel", "lostpointercapture"])
    button.addEventListener(name, () => keys.clear());
}
room.addEventListener("pointerdown", (event) => {
  if (event.target.closest("[id^=cab-]")) return;
  const p = room.createSVGPoint();
  p.x = event.clientX;
  p.y = event.clientY;
  const local = p.matrixTransform(room.getScreenCTM().inverse());
  if (walkable(local.x, local.y)) moveTo(local);
  else room.focus({ preventScroll: true });
});
function tick(now) {
  const dt = Math.min((now - last) / 1000, 0.05);
  last = now;
  let dx = 0,
    dy = 0;
  if (route.length) {
    position = followRoute(position, route, 230 * dt);
  } else {
    dx = Number(keys.has("ArrowRight")) - Number(keys.has("ArrowLeft"));
    dy = Number(keys.has("ArrowDown")) - Number(keys.has("ArrowUp"));
    const length = Math.hypot(dx, dy);
    if (length) {
      dx /= length;
      dy /= length;
    }
  }
  const x = position.x + dx * 230 * dt,
    y = position.y + dy * 230 * dt;
  if (walkable(x, position.y)) position.x = x;
  if (walkable(position.x, y)) position.y = y;
  for (const [id, actor] of Object.entries(actors)) {
    if (reducedMotion.matches && actor.route.length) {
      actor.position = actor.route.at(-1);
      actor.route = [];
    } else actor.position = followRoute(actor.position, actor.route, 165 * dt);
    document.getElementById(id + "-actor").style.transform =
      `translate(${actor.position.x}px,${actor.position.y}px)`;
  }
  draw();
  layoutBubbles();
  requestAnimationFrame(tick);
}
draw();
requestAnimationFrame(tick);
