// Pure ES module for After Hours spectator replay state machine, scrubber bounds, and binary packet parsing.

export const REDACTED_TEXT_LABEL = "[redacted or expired]";
const VALID_SPEEDS = new Set(["0.5", "1", "2", "4"]);
const MESSAGE_KINDS = new Set(["visitor_message", "agent_reply", "agent_speech"]);

export function formatModeBadge(mode) {
  return mode === "replay"
    ? { mode: "replay", label: "REPLAY" }
    : { mode: "live", label: "LIVE" };
}

export function clampEventIndex(value, minId, maxId) {
  const min = Number.isFinite(Number(minId)) ? Math.trunc(Number(minId)) : 0;
  const max = Number.isFinite(Number(maxId)) ? Math.trunc(Number(maxId)) : 0;
  if (max < 1 || min < 1 || min > max) return 0;
  const num = Number.isFinite(Number(value)) ? Math.trunc(Number(value)) : min;
  return Math.max(min, Math.min(max, num));
}

export function formatEventSummary(event) {
  if (!event || typeof event !== "object") return "No event selected";
  if (MESSAGE_KINDS.has(event.kind)) {
    if (event.text_redacted || event.text === null || event.text === undefined) {
      return REDACTED_TEXT_LABEL;
    }
    const speaker =
      event.payload?.speaker ||
      (event.kind === "visitor_message" ? "Visitor" : "Resident");
    return `${speaker}: ${event.text}`;
  }
  return String(event.summary || event.kind || "Event");
}

export function parseReplayPacket(buffer) {
  if (!(buffer instanceof ArrayBuffer) || buffer.byteLength < 5 || buffer.byteLength > 266240) {
    return null;
  }
  try {
    const view = new DataView(buffer);
    const headerLen = view.getUint32(0, false);
    if (headerLen < 2 || headerLen > 4096 || 4 + headerLen > buffer.byteLength) {
      return null;
    }
    const meta = JSON.parse(
      new TextDecoder().decode(new Uint8Array(buffer, 4, headerLen)),
    );
    if (!meta || meta.mode !== "replay" || meta.phase !== "replay") {
      return null;
    }
    const png = new Uint8Array(buffer, 4 + headerLen);
    if (png.byteLength > 262144) return null;
    return { meta, png };
  } catch {
    return null;
  }
}

export class ReplayTimelineController {
  constructor({
    fetchFn = (...args) => globalThis.fetch(...args),
    wsFactory = (url) => new globalThis.WebSocket(url),
    locationObj = globalThis.location || { protocol: "http:", host: "127.0.0.1:8791" },
    onUpdate = () => {},
    onStreamFrame = () => {},
  } = {}) {
    this.fetchFn = fetchFn;
    this.wsFactory = wsFactory;
    this.locationObj = locationObj;
    this.onUpdate = onUpdate;
    this.onStreamFrame = onStreamFrame;

    this.mode = "live";
    this.residentId = "moss";
    this.playing = false;
    this.speed = "1";
    this.timeline = null;
    this.currentEventId = 0;
    this.snapshot = null;
    this.error = null;
    this.socket = null;
    this._requestToken = 0;
  }

  isEmpty() {
    return !this.timeline || !this.timeline.total_events || this.timeline.total_events < 1;
  }

  sequenceLabel() {
    if (this.mode !== "replay") return "LIVE";
    const total = this.timeline?.total_events || 0;
    const evId = this.currentEventId || 0;
    const seq = this.snapshot?.seq ?? 0;
    return `REPLAY · #${evId}/${total} · SEQ ${seq}`;
  }

  _closeSocket() {
    if (this.socket) {
      const sock = this.socket;
      this.socket = null;
      try {
        sock.close();
      } catch {}
    }
    this.playing = false;
  }

  _emit() {
    this.onUpdate({
      mode: this.mode,
      residentId: this.residentId,
      playing: this.playing,
      speed: this.speed,
      timeline: this.timeline,
      currentEventId: this.currentEventId,
      snapshot: this.snapshot,
      empty: this.isEmpty(),
      error: this.error,
      sequenceLabel: this.sequenceLabel(),
    });
  }

  async enterReplay(residentId = this.residentId) {
    this._closeSocket();
    this.residentId = residentId;
    this.mode = "replay";
    this.error = null;
    const token = ++this._requestToken;
    this._emit();

    try {
      const res = await this.fetchFn(
        `/arcade/api/replays/timeline?resident=${encodeURIComponent(residentId)}&buckets=200`,
        { cache: "no-store" },
      );
      if (!res.ok) throw new Error(`Replay timeline unavailable (${res.status})`);
      const timeline = await res.json();
      if (token !== this._requestToken || this.mode !== "replay") return;
      this.timeline = timeline;
      if (!timeline.total_events || timeline.max_event_id == null) {
        this.currentEventId = 0;
        this.snapshot = null;
        this._emit();
        return;
      }
      this.currentEventId = clampEventIndex(
        timeline.max_event_id,
        timeline.min_event_id,
        timeline.max_event_id,
      );
      await this.scrubTo(this.currentEventId);
    } catch (err) {
      if (token !== this._requestToken) return;
      this.error = err?.message || "Replay unavailable";
      this._emit();
    }
  }

  returnToLive() {
    this._requestToken++;
    this._closeSocket();
    this.mode = "live";
    this.error = null;
    this._emit();
  }

  onResidentChanged(newResidentId) {
    this.residentId = newResidentId;
    this.timeline = null;
    this.snapshot = null;
    this.currentEventId = 0;
    this.returnToLive();
  }

  async scrubTo(eventId) {
    if (this.mode !== "replay" || this.isEmpty()) return;
    const target = clampEventIndex(
      eventId,
      this.timeline.min_event_id,
      this.timeline.max_event_id,
    );
    if (target < 1) return;
    this.currentEventId = target;
    if (this.socket && this.socket.readyState === 1) {
      try {
        this.socket.send(JSON.stringify({ op: "pause" }));
        this.socket.send(JSON.stringify({ op: "seek", event_id: target }));
      } catch {}
      this.playing = false;
    }
    const token = ++this._requestToken;
    this.error = null;
    try {
      const res = await this.fetchFn(
        `/arcade/api/replays/snapshot?resident=${encodeURIComponent(this.residentId)}&event_id=${target}`,
        { cache: "no-store" },
      );
      if (!res.ok) throw new Error(`Replay snapshot unavailable (${res.status})`);
      const snapshot = await res.json();
      if (token !== this._requestToken || this.mode !== "replay") return;
      this.snapshot = snapshot;
      this.currentEventId = snapshot.event_id;
      this._emit();
    } catch (err) {
      if (token !== this._requestToken) return;
      this.error = err?.message || "Replay snapshot unavailable";
      this._emit();
    }
  }

  async step(delta) {
    if (this.mode !== "replay" || this.isEmpty()) return;
    this._closeSocket();
    const stepDelta = delta < 0 ? -1 : 1;
    await this.scrubTo(this.currentEventId + stepDelta);
  }

  setSpeed(nextSpeed) {
    const speedStr = String(nextSpeed);
    if (!VALID_SPEEDS.has(speedStr)) return;
    this.speed = speedStr;
    if (this.playing && this.socket && this.socket.readyState === 1) {
      try {
        this.socket.send(JSON.stringify({ op: "play", speed: this.speed }));
      } catch {}
    }
    this._emit();
  }

  togglePlay() {
    if (this.mode !== "replay" || this.isEmpty()) return;
    if (this.playing) {
      if (this.socket && this.socket.readyState === 1) {
        try {
          this.socket.send(JSON.stringify({ op: "pause" }));
        } catch {}
      }
      this.playing = false;
      this._emit();
      return;
    }
    this._startPlaybackStream();
  }

  _startPlaybackStream() {
    this._closeSocket();
    const startAt =
      this.currentEventId >= (this.timeline?.max_event_id || 1)
        ? this.timeline.min_event_id || 1
        : Math.max(1, this.currentEventId);
    const scheme = this.locationObj.protocol === "https:" ? "wss:" : "ws:";
    const wsUrl =
      `${scheme}//${this.locationObj.host}/arcade/api/replays/stream/${encodeURIComponent(this.residentId)}` +
      `?from_event=${startAt}&speed=${encodeURIComponent(this.speed)}&max_events=200`;
    const sock = this.wsFactory(wsUrl);
    sock.binaryType = "arraybuffer";
    this.socket = sock;
    this.playing = true;
    this._emit();

    sock.onmessage = (event) => {
      if (this.socket !== sock || this.mode !== "replay") return;
      const parsed = parseReplayPacket(event.data);
      if (!parsed) return;
      this.currentEventId = parsed.meta.event_id;
      if (this.timeline) {
        this.timeline.total_events = Math.max(
          this.timeline.total_events || 0,
          parsed.meta.total_events || 0,
        );
      }
      this.onStreamFrame(parsed.meta, parsed.png);
      if (
        this.timeline &&
        this.timeline.max_event_id &&
        parsed.meta.event_id >= this.timeline.max_event_id
      ) {
        this.playing = false;
      }
      this._emit();
    };
    sock.onclose = () => {
      if (this.socket !== sock) return;
      this.socket = null;
      this.playing = false;
      this._emit();
    };
    sock.onerror = () => {
      if (this.socket !== sock) return;
      try {
        sock.close();
      } catch {}
    };
  }
}
