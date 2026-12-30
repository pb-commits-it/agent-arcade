import test from "node:test";
import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { existsSync } from "node:fs";
import { mkdtemp, readFile, rm } from "node:fs/promises";
import net from "node:net";
import path from "node:path";
import { fileURLToPath } from "node:url";

import {
  ReplayTimelineController,
  clampEventIndex,
  formatEventSummary,
  formatModeBadge,
  parseReplayPacket,
} from "../web/replay-timeline.js";

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");

function findPython() {
  if (process.env.ARCADE_PYTHON) return process.env.ARCADE_PYTHON;
  const localVenv = path.join(ROOT, ".venv/bin/python");
  if (existsSync(localVenv)) return localVenv;
  return "python3";
}

function findChromeBinary() {
  if (process.env.ARCADE_CHROME_BIN && existsSync(process.env.ARCADE_CHROME_BIN)) {
    return process.env.ARCADE_CHROME_BIN;
  }
  const candidates = [
    "google-chrome",
    "google-chrome-stable",
    "chromium",
    "chromium-browser",
  ];
  const dirs = (process.env.PATH || "").split(path.delimiter).filter(Boolean);
  for (const name of candidates) {
    for (const dir of dirs) {
      const full = path.join(dir, name);
      if (existsSync(full)) return full;
    }
  }
  return null;
}

function getFreePort() {
  return new Promise((resolve, reject) => {
    const srv = net.createServer();
    srv.listen(0, "127.0.0.1", () => {
      const { port } = srv.address();
      srv.close((err) => (err ? reject(err) : resolve(port)));
    });
    srv.on("error", reject);
  });
}

function buildReplayPacket(meta, pngBytes = new Uint8Array([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a])) {
  const hdr = new TextEncoder().encode(JSON.stringify(meta));
  const out = new Uint8Array(4 + hdr.length + pngBytes.length);
  new DataView(out.buffer).setUint32(0, hdr.length, false);
  out.set(hdr, 4);
  out.set(pngBytes, 4 + hdr.length);
  return out.buffer;
}

test("pure helpers format badges, clamp bounds, format redacted summaries, and parse binary packets", () => {
  assert.deepEqual(formatModeBadge("live"), { mode: "live", label: "LIVE" });
  assert.deepEqual(formatModeBadge("replay"), { mode: "replay", label: "REPLAY" });

  assert.equal(clampEventIndex(0, 1, 20), 1);
  assert.equal(clampEventIndex(55, 1, 20), 20);
  assert.equal(clampEventIndex(7, 1, 20), 7);
  assert.equal(clampEventIndex(3, 0, 0), 0);

  assert.equal(
    formatEventSummary({
      kind: "visitor_message",
      summary: "Visitor message #1",
      text: "Hello Moss!",
      text_redacted: false,
    }),
    "Visitor: Hello Moss!",
  );
  assert.equal(
    formatEventSummary({
      kind: "visitor_message",
      summary: "Visitor message #1",
      text: null,
      text_redacted: true,
    }),
    "[redacted or expired]",
  );
  assert.equal(
    formatEventSummary({
      kind: "action_commit",
      summary: "Pressed a (10f)",
    }),
    "Pressed a (10f)",
  );

  const pkt = buildReplayPacket({
    mode: "replay",
    phase: "replay",
    resident_id: "moss",
    event_id: 4,
    total_events: 10,
    action_seq: 2,
    game_id: "tobu-tobu-girl-deluxe",
    game_frame: 140,
    kind: "action_commit",
    entry_hash: "a".repeat(64),
    published_at: 1000,
  });
  const parsed = parseReplayPacket(pkt);
  assert.equal(parsed.meta.mode, "replay");
  assert.equal(parsed.meta.event_id, 4);
  assert.equal(parsed.png.byteLength, 8);

  // Reject non-replay packets or truncated buffers
  const badPkt = buildReplayPacket({ mode: "live", phase: "running" });
  assert.equal(parseReplayPacket(badPkt), null);
  assert.equal(parseReplayPacket(new ArrayBuffer(2)), null);
});

test("ReplayTimelineController manages live-vs-replay state machine, empty journals, stepping, and resident switch cleanup", async () => {
  const calls = [];
  let wsClosed = 0;
  const fakeFetch = async (url) => {
    calls.push(url);
    if (url.includes("/api/replays/timeline") && url.includes("resident=kit")) {
      return {
        ok: true,
        async json() {
          return {
            mode: "replay",
            resident_id: "kit",
            total_events: 0,
            min_event_id: null,
            max_event_id: null,
            head_hash: "0".repeat(64),
            chain_verified: true,
            points: [],
          };
        },
      };
    }
    if (url.includes("/api/replays/timeline")) {
      return {
        ok: true,
        async json() {
          return {
            mode: "replay",
            resident_id: "moss",
            total_events: 5,
            min_event_id: 1,
            max_event_id: 5,
            head_hash: "b".repeat(64),
            chain_verified: true,
            points: [
              { event_id: 1, seq: 0, kind: "baseline", summary: "Baseline (fresh_boot)" },
              { event_id: 5, seq: 3, kind: "visitor_message", summary: "Visitor message #1" },
            ],
          };
        },
      };
    }
    if (url.includes("/api/replays/snapshot")) {
      const evId = Number(new URL(url, "http://127.0.0.1").searchParams.get("event_id"));
      return {
        ok: true,
        async json() {
          return {
            mode: "replay",
            resident_id: "moss",
            event_id: evId,
            seq: Math.max(0, evId - 2),
            game_id: "tobu-tobu-girl-deluxe",
            game_title: "Tobu Tobu Girl Deluxe",
            game_frame: 120 + evId * 10,
            location: "cabinet",
            has_frame: true,
            frame_url: `/arcade/api/replays/frame?resident=moss&event_id=${evId}`,
            entry_hash: "c".repeat(64),
            chain_verified: true,
            event: {
              event_id: evId,
              kind: evId === 5 ? "visitor_message" : "action_commit",
              summary: evId === 5 ? "Visitor message #1" : "Pressed a (10f)",
              text: null,
              text_redacted: evId === 5,
            },
            recent_messages: [],
          };
        },
      };
    }
    return { ok: false, status: 404 };
  };

  const fakeWsFactory = () => ({
    binaryType: "arraybuffer",
    readyState: 1,
    sent: [],
    send(msg) { this.sent.push(msg); },
    close() { wsClosed++; },
  });

  const updates = [];
  const ctrl = new ReplayTimelineController({
    fetchFn: fakeFetch,
    wsFactory: fakeWsFactory,
    locationObj: { protocol: "http:", host: "127.0.0.1:8791" },
    onUpdate: (snap) => updates.push(snap),
  });

  assert.equal(ctrl.mode, "live");
  await ctrl.enterReplay("moss");
  assert.equal(ctrl.mode, "replay");
  assert.equal(ctrl.currentEventId, 5);
  assert.equal(ctrl.sequenceLabel(), "REPLAY · #5/5 · SEQ 3");
  assert.equal(formatEventSummary(ctrl.snapshot.event), "[redacted or expired]");

  await ctrl.step(-1);
  assert.equal(ctrl.currentEventId, 4);
  assert.equal(ctrl.sequenceLabel(), "REPLAY · #4/5 · SEQ 2");

  // Play opens WS; resident switch cancels WS and returns cleanly to live
  ctrl.togglePlay();
  assert.equal(ctrl.playing, true);
  ctrl.onResidentChanged("june");
  assert.equal(ctrl.mode, "live");
  assert.equal(ctrl.playing, false);
  assert.ok(wsClosed >= 1);

  // Empty journal disables controls gracefully with zero errors
  await ctrl.enterReplay("kit");
  assert.equal(ctrl.mode, "replay");
  assert.equal(ctrl.isEmpty(), true);
  assert.equal(ctrl.currentEventId, 0);
  ctrl.returnToLive();
  assert.equal(ctrl.mode, "live");
});

test("headless Chrome CDP renders live vs replay UI, timeline scrubber, state inspector, and 160x144 PNG with zero console or CSP errors", async (t) => {
  const chromeBin = findChromeBinary();
  if (!chromeBin) {
    if (process.env.ARCADE_REQUIRE_BROWSER === "1") {
      assert.fail("ARCADE_REQUIRE_BROWSER=1 set but no Chrome/Chromium binary found");
    }
    t.skip("No Chrome/Chromium binary found on ARCADE_CHROME_BIN or PATH");
    return;
  }

  // Short /tmp dir (<= 24 chars) so Chrome's Unix domain socket never hits SUN_LEN
  const cdpTmp = await mkdtemp("/tmp/ah-cdp-");
  const stateDir = await mkdtemp("/tmp/ah-ui-");
  const enginePort = await getFreePort();
  const edgePort = await getFreePort();
  const engineOrigin = `http://127.0.0.1:${enginePort}`;
  const edgeOrigin = `http://127.0.0.1:${edgePort}`;

  let stackProc = null;
  let chromeProc = null;
  let cdpWs = null;

  try {
    // Launch in-process ephemeral engine + public edge via Python using create_app + create_public_app
    const bootCode = `
import os, sys, threading, time
from pathlib import Path
import uvicorn
from arcade.server import create_app
from arcade.public import create_public_app

state_dir = Path(sys.argv[1])
engine_port = int(sys.argv[2])
edge_port = int(sys.argv[3])
engine_origin = f"http://127.0.0.1:{engine_port}"
edge_origin = f"http://127.0.0.1:{edge_port}"

engine_app = create_app(state_dir, continuous=False)
eng_cfg = uvicorn.Config(engine_app, host="127.0.0.1", port=engine_port, log_level="error", access_log=False)
eng_srv = uvicorn.Server(eng_cfg)
eng_srv.install_signal_handlers = lambda: None
t1 = threading.Thread(target=eng_srv.run, daemon=True)
t1.start()
while not eng_srv.started:
    if not t1.is_alive():
        raise RuntimeError("engine uvicorn exited before starting")
    time.sleep(0.05)

ingress_token = (state_dir / "ingress-token").read_text().strip()
edge_app = create_public_app(
    upstream=engine_origin,
    public_origin=edge_origin,
    token=ingress_token,
    start_streams=True,
)
edge_cfg = uvicorn.Config(edge_app, host="127.0.0.1", port=edge_port, log_level="error", access_log=False)
edge_srv = uvicorn.Server(edge_cfg)
edge_srv.install_signal_handlers = lambda: None
t2 = threading.Thread(target=edge_srv.run, daemon=True)
t2.start()
while not edge_srv.started:
    if not t2.is_alive():
        raise RuntimeError("edge uvicorn exited before starting")
    time.sleep(0.05)

print("READY", flush=True)
try:
    while True:
        time.sleep(0.5)
except KeyboardInterrupt:
    pass
finally:
    edge_srv.should_exit = True
    eng_srv.should_exit = True
`;

    stackProc = spawn(
      findPython(),
      ["-c", bootCode, stateDir, String(enginePort), String(edgePort)],
      {
        cwd: ROOT,
        env: {
          ...process.env,
          SDL_VIDEODRIVER: "dummy",
          SDL_AUDIODRIVER: "dummy",
          PYTHONDONTWRITEBYTECODE: "1",
        },
        stdio: ["ignore", "pipe", "pipe"],
      },
    );
    await new Promise((resolve, reject) => {
      let errOut = "";
      const timer = setTimeout(() => reject(new Error(`Stack boot timeout: ${errOut}`)), 90000);
      stackProc.stderr.on("data", (c) => { errOut += c.toString(); });
      stackProc.stdout.on("data", (c) => {
        if (c.toString().includes("READY")) {
          clearTimeout(timer);
          resolve();
        }
      });
      stackProc.on("exit", (code) => {
        clearTimeout(timer);
        reject(new Error(`Stack exited early (${code}): ${errOut}`));
      });
    });

    // Seed several actions + a message on Moss so replay timeline has rich events
    const controlToken = (await readFile(path.join(stateDir, "control-token"), "utf8")).trim();
    const claim = await (
      await fetch(`${engineOrigin}/control/claim?resident=moss`, {
        method: "POST",
        headers: {
          Authorization: `Bearer ${controlToken}`,
          "Content-Type": "application/json",
        },
        body: JSON.stringify({ owner: "cdp-seeder" }),
      })
    ).json();
    await fetch(`${engineOrigin}/control/turn?resident=moss`, {
      method: "POST",
      headers: {
        Authorization: `Bearer ${controlToken}`,
        "Content-Type": "application/json",
      },
      body: JSON.stringify({ owner: "cdp-seeder", epoch: claim.epoch, actions: 6 }),
    });
    for (let i = 0; i < 4; i++) {
      await fetch(`${engineOrigin}/control/act?resident=moss`, {
        method: "POST",
        headers: {
          Authorization: `Bearer ${controlToken}`,
          "Content-Type": "application/json",
        },
        body: JSON.stringify({
          owner: "cdp-seeder",
          epoch: claim.epoch,
          action_id: `cdp-act-000${i}`,
          expected_seq: i,
          buttons: ["start"],
          frames: 12,
        }),
      });
    }
    await fetch(`${engineOrigin}/api/messages?resident=moss`, {
      method: "POST",
      headers: { "Content-Type": "application/json", Origin: engineOrigin },
      body: JSON.stringify({ request_id: "cdp-msg-00001", text: "Hello from CDP test" }),
    });

    // Launch real headless Chrome with zero-egress/zero-telemetry flags (sandbox preserved!)
    const profileDir = path.join(cdpTmp, "p");
    chromeProc = spawn(
      chromeBin,
      [
        "--headless=new",
        "--disable-gpu",
        "--remote-debugging-port=0",
        `--user-data-dir=${profileDir}`,
        "--password-store=basic",
        "--no-first-run",
        "--disable-background-networking",
        "--disable-component-update",
        "--no-pings",
        "--metrics-recording-only",
        "--disable-sync",
        "--proxy-server=http://127.0.0.1:1",
        "--proxy-bypass-list=127.0.0.1,localhost",
        "about:blank",
      ],
      {
        detached: true,
        env: { ...process.env, TMPDIR: cdpTmp },
        stdio: ["ignore", "pipe", "pipe"],
      },
    );

    const debugWsUrl = await new Promise((resolve, reject) => {
      let buf = "";
      const timer = setTimeout(() => reject(new Error(`Chrome CDP startup timeout: ${buf}`)), 30000);
      chromeProc.stderr.on("data", (chunk) => {
        buf += chunk.toString();
        const match = buf.match(/DevTools listening on (ws:\/\/127\.0\.0\.1:\d+\/devtools\/browser\/[^\s]+)/);
        if (match) {
          clearTimeout(timer);
          resolve(match[1]);
        }
      });
      chromeProc.on("exit", (code) => {
        clearTimeout(timer);
        reject(new Error(`Chrome exited early (${code}): ${buf}`));
      });
    });

    const debugPort = new URL(debugWsUrl).port;
    const targets = await (await fetch(`http://127.0.0.1:${debugPort}/json/list`)).json();
    const pageTarget = targets.find((item) => item.type === "page") || targets[0];
    assert.ok(pageTarget?.webSocketDebuggerUrl, "Expected CDP page target");

    cdpWs = new WebSocket(pageTarget.webSocketDebuggerUrl);
    await new Promise((resolve, reject) => {
      cdpWs.addEventListener("open", resolve, { once: true });
      cdpWs.addEventListener("error", reject, { once: true });
    });

    let nextMsgId = 1;
    const pendingCdp = new Map();
    const consoleErrors = [];
    const pageExceptions = [];

    cdpWs.addEventListener("message", (ev) => {
      const msg = JSON.parse(String(ev.data));
      if (msg.id && pendingCdp.has(msg.id)) {
        const { resolve, reject } = pendingCdp.get(msg.id);
        pendingCdp.delete(msg.id);
        if (msg.error) reject(new Error(msg.error.message));
        else resolve(msg.result);
        return;
      }
      if (msg.method === "Runtime.consoleAPICalled" && msg.params?.type === "error") {
        consoleErrors.push(JSON.stringify(msg.params.args));
      }
      if (msg.method === "Runtime.exceptionThrown") {
        pageExceptions.push(JSON.stringify(msg.params.exceptionDetails));
      }
      if (msg.method === "Log.entryAdded" && msg.params?.entry?.level === "error") {
        consoleErrors.push(msg.params.entry.text);
      }
    });

    const cdp = (method, params = {}) =>
      new Promise((resolve, reject) => {
        const id = nextMsgId++;
        const timer = setTimeout(() => {
          pendingCdp.delete(id);
          reject(new Error(`CDP timeout on ${method}`));
        }, 15000);
        pendingCdp.set(id, {
          resolve: (val) => { clearTimeout(timer); resolve(val); },
          reject: (err) => { clearTimeout(timer); reject(err); },
        });
        cdpWs.send(JSON.stringify({ id, method, params }));
      });

    const evalJs = async (expression) => {
      const res = await cdp("Runtime.evaluate", {
        expression,
        awaitPromise: true,
        returnByValue: true,
      });
      if (res.exceptionDetails) {
        throw new Error(`JS error: ${JSON.stringify(res.exceptionDetails)}`);
      }
      return res.result?.value;
    };

    await cdp("Page.enable");
    await cdp("Runtime.enable");
    await cdp("Log.enable");
    await cdp("Page.navigate", { url: `${edgeOrigin}/arcade/` });

    // Wait for page + app.js module boot + live stream + 160x144 image load
    await evalJs(`new Promise((resolve, reject) => {
      const deadline = Date.now() + 10000;
      const tick = () => {
        const badge = document.getElementById("stream-mode-badge");
        const conn = document.getElementById("connection")?.textContent || "";
        const img = document.getElementById("large-screen");
        if (
          badge &&
          conn.includes("STREAMS CONNECTED") &&
          img &&
          img.complete &&
          img.naturalWidth === 160 &&
          img.naturalHeight === 144
        ) {
          resolve(true);
        } else if (Date.now() > deadline) {
          reject(new Error("Timed out waiting for initial LIVE screen: conn=" + conn));
        } else {
          setTimeout(tick, 100);
        }
      };
      tick();
    })`);

    const liveState = await evalJs(`({
      badgeText: document.getElementById("stream-mode-badge").textContent.trim(),
      badgeMode: document.getElementById("stream-mode-badge").dataset.mode,
      frameMode: document.querySelector(".screen-frame").dataset.mode,
      panelHidden: document.getElementById("replay-panel").hidden,
      imgW: document.getElementById("large-screen").naturalWidth,
      imgH: document.getElementById("large-screen").naturalHeight,
    })`);
    assert.equal(liveState.badgeText, "LIVE");
    assert.equal(liveState.badgeMode, "live");
    assert.equal(liveState.frameMode, "live");
    assert.equal(liveState.panelHidden, true);
    assert.equal(liveState.imgW, 160);
    assert.equal(liveState.imgH, 144);

    // Switch to REPLAY mode
    await evalJs(`document.getElementById("mode-replay").click()`);
    await evalJs(`new Promise((resolve, reject) => {
      const deadline = Date.now() + 10000;
      const tick = () => {
        const seq = document.getElementById("sequence")?.textContent || "";
        const ev = document.getElementById("inspector-event")?.textContent || "";
        const img = document.getElementById("large-screen");
        if (seq.startsWith("REPLAY · #") && ev.startsWith("#") && img.complete && img.naturalWidth === 160) {
          resolve(true);
        } else if (Date.now() > deadline) {
          reject(new Error("Timed out waiting for REPLAY snapshot: seq=" + seq + " ev=" + ev));
        } else {
          setTimeout(tick, 100);
        }
      };
      tick();
    })`);

    const replayState1 = await evalJs(`({
      badgeText: document.getElementById("stream-mode-badge").textContent.trim(),
      badgeMode: document.getElementById("stream-mode-badge").dataset.mode,
      frameMode: document.querySelector(".screen-frame").dataset.mode,
      panelHidden: document.getElementById("replay-panel").hidden,
      sequence: document.getElementById("sequence").textContent.trim(),
      scrubberVal: Number(document.getElementById("timeline-scrubber").value),
      scrubberMax: Number(document.getElementById("timeline-scrubber").max),
      inspectorEvent: document.getElementById("inspector-event").textContent.trim(),
      inspectorGame: document.getElementById("inspector-game").textContent.trim(),
      inspectorLocation: document.getElementById("inspector-location").textContent.trim(),
      inspectorKind: document.getElementById("inspector-kind").textContent.trim(),
      inspectorIntegrity: document.getElementById("inspector-integrity").textContent.trim(),
      imgW: document.getElementById("large-screen").naturalWidth,
      imgH: document.getElementById("large-screen").naturalHeight,
    })`);
    assert.equal(replayState1.badgeText, "REPLAY");
    assert.equal(replayState1.badgeMode, "replay");
    assert.equal(replayState1.frameMode, "replay");
    assert.equal(replayState1.panelHidden, false);
    assert.match(replayState1.sequence, /^REPLAY · #\d+\/\d+ · SEQ \d+$/);
    assert.ok(replayState1.scrubberMax >= 5);
    assert.equal(replayState1.scrubberVal, replayState1.scrubberMax);
    assert.equal(replayState1.inspectorLocation, "cabinet");
    assert.match(replayState1.inspectorIntegrity, /Verified/i);
    assert.equal(replayState1.imgW, 160);
    assert.equal(replayState1.imgH, 144);

    // Click Prev and verify scrubber decrements and inspector updates
    await evalJs(`document.getElementById("replay-prev").click()`);
    await evalJs(`new Promise((resolve, reject) => {
      const target = ${replayState1.scrubberVal - 1};
      const deadline = Date.now() + 8000;
      const tick = () => {
        if (Number(document.getElementById("timeline-scrubber").value) === target &&
            document.getElementById("inspector-event").textContent.includes("#" + target)) {
          resolve(true);
        } else if (Date.now() > deadline) {
          reject(new Error("Timed out waiting for Prev scrub"));
        } else {
          setTimeout(tick, 80);
        }
      };
      tick();
    })`);

    // Return to LIVE immediately
    await evalJs(`document.getElementById("replay-return-live").click()`);
    const backToLive = await evalJs(`({
      badgeText: document.getElementById("stream-mode-badge").textContent.trim(),
      badgeMode: document.getElementById("stream-mode-badge").dataset.mode,
      frameMode: document.querySelector(".screen-frame").dataset.mode,
      panelHidden: document.getElementById("replay-panel").hidden,
    })`);
    assert.equal(backToLive.badgeText, "LIVE");
    assert.equal(backToLive.badgeMode, "live");
    assert.equal(backToLive.frameMode, "live");
    assert.equal(backToLive.panelHidden, true);

    assert.deepEqual(consoleErrors, [], `Unexpected console/CSP errors: ${consoleErrors.join("; ")}`);
    assert.deepEqual(pageExceptions, [], `Unexpected JS exceptions: ${pageExceptions.join("; ")}`);
  } finally {
    try { cdpWs?.close(); } catch {}
    const killProc = async (proc, killGroup = false) => {
      if (!proc) return;
      const sendSig = (sig) => {
        try {
          if (killGroup && proc.pid) process.kill(-proc.pid, sig);
          else proc.kill(sig);
        } catch {}
      };
      if (proc.exitCode === null && proc.signalCode === null) {
        sendSig("SIGTERM");
        await Promise.race([
          new Promise((r) => proc.once("exit", r)),
          new Promise((r) => setTimeout(() => { sendSig("SIGKILL"); r(); }, 3000)),
        ]);
      }
      if (killGroup) {
        sendSig("SIGKILL");
      }
    };
    await killProc(chromeProc, true);
    await killProc(stackProc, false);
    await rm(cdpTmp, { recursive: true, force: true, maxRetries: 10, retryDelay: 100 });
    await rm(stateDir, { recursive: true, force: true, maxRetries: 10, retryDelay: 100 });
  }
});
