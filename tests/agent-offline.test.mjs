import test from "node:test";
import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { existsSync } from "node:fs";
import { mkdtemp, readFile, rm } from "node:fs/promises";
import net from "node:net";
import { tmpdir } from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const MOCK_ACP = path.join(ROOT, "tests/mock-acp-agent.mjs");

function findPython() {
  if (process.env.ARCADE_PYTHON) return process.env.ARCADE_PYTHON;
  const localVenv = path.join(ROOT, ".venv/bin/python");
  if (existsSync(localVenv)) return localVenv;
  return "python3";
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

async function waitForHealth(origin, proc, timeoutMs = 20000) {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    if (proc && (proc.exitCode !== null || proc.signalCode !== null)) {
      throw new Error(`Engine exited early (code=${proc.exitCode})`);
    }
    try {
      const res = await fetch(origin + "/healthz");
      if (res.ok) return;
    } catch {}
    await new Promise((r) => setTimeout(r, 150));
  }
  throw new Error(`Timed out waiting for ${origin}/healthz`);
}

function runNodeScript(scriptRel, env, timeoutMs = 45000) {
  return new Promise((resolve, reject) => {
    const child = spawn(process.execPath, [path.join(ROOT, scriptRel)], {
      cwd: ROOT,
      env,
      stdio: ["ignore", "pipe", "pipe"],
    });
    let out = "", err = "";
    const timer = setTimeout(() => {
      child.kill("SIGKILL");
      reject(new Error(`Timeout running ${scriptRel}: ${err || out}`));
    }, timeoutMs);
    child.stdout.on("data", (c) => { out += c.toString(); });
    child.stderr.on("data", (c) => { err += c.toString(); });
    child.on("close", (code) => {
      clearTimeout(timer);
      resolve({ code, out, err });
    });
  });
}

test("supervisor, resident runner, manager runner, and MCP tools execute end-to-end offline at $0", async () => {
  const tempRoot = await mkdtemp(path.join(tmpdir(), "arcade-offline-e2e-"));
  const stateDir = path.join(tempRoot, "engine-state");
  const workerState = path.join(tempRoot, "worker-state");
  const port = await getFreePort();
  const origin = `http://127.0.0.1:${port}`;
  let server;
  try {
    server = spawn(
      findPython(),
      [
        "-m", "uvicorn", "arcade.server:create_production_app",
        "--factory", "--host", "127.0.0.1", "--port", String(port), "--no-access-log",
      ],
      {
        cwd: ROOT,
        env: {
          ...process.env,
          ARCADE_STATE: stateDir,
          ARCADE_ACTIVE_SECONDS: "1",
          SDL_VIDEODRIVER: "dummy",
          SDL_AUDIODRIVER: "dummy",
          PYTHONDONTWRITEBYTECODE: "1",
        },
        stdio: ["ignore", "pipe", "pipe"],
      },
    );
    await waitForHealth(origin, server);

    // Seed two visitor messages for Moss: one normal question and one [dismiss] item.
    const msgReply = await fetch(`${origin}/api/messages?resident=moss`, {
      method: "POST",
      headers: { "Content-Type": "application/json", Origin: origin },
      body: JSON.stringify({ request_id: "e2e-msg-reply-001", text: "How is this level going?" }),
    });
    assert.equal(msgReply.status, 200);

    // Copy tokens so workerState mirrors stateDir layout or share stateDir cleanly in local mode.
    const baseEnv = {
      ...process.env,
      ARCADE_URL: origin,
      ARCADE_WORKER_STATE: stateDir,
      ARCADE_ACP_ENTRY: MOCK_ACP,
      ARCADE_MOCK_AUTH: "1",
      ARCADE_SUPERVISOR_POLL_MS: "250",
    };

    // 1. Run real arcade-supervisor.mjs until Moss, June, Kit, and Manager all finish 1 turn!
    const finished = new Set();
    const sup = spawn(process.execPath, [path.join(ROOT, "agent/arcade-supervisor.mjs")], {
      cwd: ROOT,
      env: baseEnv,
      stdio: ["ignore", "pipe", "pipe"],
    });
    let supLogs = "";
    await new Promise((resolve, reject) => {
      const deadline = setTimeout(() => {
        sup.kill("SIGKILL");
        reject(new Error(`Supervisor timed out; finished=${[...finished]} logs=${supLogs}`));
      }, 60000);
      sup.stdout.on("data", (chunk) => {
        supLogs += chunk.toString();
        for (const line of chunk.toString().split("\n")) {
          if (!line.trim()) continue;
          try {
            const ev = JSON.parse(line);
            if (ev.event === "worker_finished" && ev.code === 0) {
              finished.add(ev.resident);
              if (["moss", "june", "kit", "manager"].every((k) => finished.has(k))) {
                clearTimeout(deadline);
                resolve();
              }
            }
          } catch {}
        }
      });
    });
    sup.kill("SIGTERM");
    await new Promise((resolve) => sup.once("close", resolve));

    // Verify ~/.codex/auth.json was NEVER symlinked inside task homes!
    assert.equal(existsSync(path.join(stateDir, "codex/auth.json")), false);
    assert.equal(existsSync(path.join(stateDir, "manager-codex/auth.json")), false);
    assert.equal(existsSync(workerState), false);

    // Verify Moss committed actions (seq >= 3), answered visitor message, and Manager set Moss's goal.
    const mossState1 = await (await fetch(`${origin}/api/state?resident=moss`)).json();
    assert.ok(mossState1.seq >= 3, `expected Moss seq >= 3, got ${mossState1.seq}`);
    assert.ok(mossState1.manager_goals.some((g) => g.resident === "moss"));
    const visitorMsg = mossState1.messages.find((m) => m.kind === "visitor");
    assert.equal(visitorMsg?.delivery, "answered");
    assert.ok(mossState1.messages.some((m) => m.kind === "agent" && m.speaker === "Moss"));

    // 2. Exercise remaining tools (dismiss, talk_to, move, choose_game, say, ack_peer, loadSession) via runner.mjs.
    const ingressToken = (await readFile(path.join(stateDir, "ingress-token"), "utf8")).trim();
    const msgDismiss = await fetch(`${origin}/api/messages?resident=moss`, {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        Origin: origin,
        Authorization: `Bearer ${ingressToken}`,
        "X-Arcade-Client": "b".repeat(64),
      },
      body: JSON.stringify({ request_id: "e2e-msg-dismiss-002", text: "[dismiss] noisy message" }),
    });
    assert.equal(msgDismiss.status, 200);

    const mossRun2 = await runNodeScript("agent/runner.mjs", {
      ...baseEnv,
      ARCADE_RESIDENT: "moss",
      ARCADE_MAX_TURNS: "1",
      ARCADE_MAX_SECONDS: "60",
      ARCADE_MOCK_SCENARIO: "full_tools",
    });
    assert.equal(mossRun2.code, 0, mossRun2.err);
    assert.match(mossRun2.out, /"resumed":true/);

    const juneRun2 = await runNodeScript("agent/runner.mjs", {
      ...baseEnv,
      ARCADE_RESIDENT: "june",
      ARCADE_MAX_TURNS: "1",
      ARCADE_MAX_SECONDS: "60",
    });
    assert.equal(juneRun2.code, 0, juneRun2.err);

    const mossState2 = await (await fetch(`${origin}/api/state?resident=moss`)).json();
    assert.notEqual(mossState2.game_id, "tobu-tobu-girl-deluxe");
    assert.ok(mossState2.messages.some((m) => m.delivery === "dismissed"));
    assert.ok(mossState2.peer_speech.some((p) => p.sender === "moss" && p.recipient === "june"));
  } finally {
    if (server && server.exitCode === null && server.signalCode === null) {
      server.kill("SIGTERM");
      await new Promise((r) => server.once("close", r));
    }
    await rm(tempRoot, { recursive: true, force: true });
  }
});
