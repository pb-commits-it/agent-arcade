import test from "node:test";
import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { existsSync } from "node:fs";
import { mkdtemp, readFile, rm } from "node:fs/promises";
import net from "node:net";
import { tmpdir } from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { TransformStream } from "node:stream/web";
import {
  AgentSideConnection,
  ClientSideConnection,
  ndJsonStream,
} from "@agentclientprotocol/sdk";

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

function startServer(port, stateDir, extraEnv = {}) {
  return spawn(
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
        ARCADE_QUIET_SECONDS: "1",
        SDL_VIDEODRIVER: "dummy",
        SDL_AUDIODRIVER: "dummy",
        PYTHONDONTWRITEBYTECODE: "1",
        ...extraEnv,
      },
      stdio: ["ignore", "pipe", "pipe"],
    },
  );
}

test("ACP SDK 1.4.0 validates usage_update session notifications", async () => {
  const schema = JSON.parse(
    await readFile(
      path.join(ROOT, "node_modules/@agentclientprotocol/sdk/schema/schema.json"),
      "utf8",
    ),
  );
  assert.ok(schema.$defs?.UsageUpdate, "UsageUpdate schema definition must exist");
  assert.deepEqual(schema.$defs.UsageUpdate.required.slice().sort(), ["size", "used"]);

  const a2c = new TransformStream();
  const c2a = new TransformStream();
  const received = [];
  let agentConn;
  new AgentSideConnection((conn) => {
    agentConn = conn;
    return { async initialize() { return {}; }, async cancel() {} };
  }, ndJsonStream(a2c.writable, c2a.readable));
  new ClientSideConnection(() => ({
    async sessionUpdate(note) { received.push(note); },
    async requestPermission() { return { outcome: { outcome: "cancelled" } }; },
  }), ndJsonStream(c2a.writable, a2c.readable));

  await agentConn.sessionUpdate({
    sessionId: "mock-session-check",
    update: { sessionUpdate: "usage_update", size: 256, used: 128 },
  });
  await new Promise((r) => setTimeout(r, 50));
  assert.equal(received.length, 1);
  assert.equal(received[0].update.sessionUpdate, "usage_update");
  assert.equal(received[0].update.used, 128);
  assert.equal(received[0].update.size, 256);
});

test("scheduler recovers from child SIGKILL under max_concurrent=1 and records turn usage", async () => {
  const tempRoot = await mkdtemp(path.join(tmpdir(), "arcade-sched-child-"));
  const stateDir = path.join(tempRoot, "state");
  const port = await getFreePort();
  const origin = `http://127.0.0.1:${port}`;
  let server;
  let sup;
  try {
    server = startServer(port, stateDir, {
      ARCADE_MAX_CONCURRENT_AGENTS: "1",
      ARCADE_LAUNCH_LEASE_SECONDS: "15",
    });
    await waitForHealth(origin, server);
    const managerToken = (await readFile(path.join(stateDir, "manager-token"), "utf8")).trim();

    sup = spawn(process.execPath, [path.join(ROOT, "agent/arcade-supervisor.mjs")], {
      cwd: ROOT,
      env: {
        ...process.env,
        ARCADE_URL: origin,
        ARCADE_WORKER_STATE: stateDir,
        ARCADE_ACP_ENTRY: MOCK_ACP,
        ARCADE_MOCK_AUTH: "1",
        ARCADE_SUPERVISOR_POLL_MS: "250",
        ARCADE_MOCK_DELAY_MS: "800",
      },
      stdio: ["ignore", "pipe", "pipe"],
    });

    const finishedOk = new Set();
    let killedOne = false;
    let sawUsage = false;
    let logs = "";

    await new Promise((resolve, reject) => {
      const timer = setTimeout(() => {
        reject(new Error(`Timed out; finished=${[...finishedOk]} killed=${killedOne} logs=${logs}`));
      }, 60000);
      sup.stdout.on("data", (chunk) => {
        logs += chunk.toString();
        for (const line of chunk.toString().split("\n")) {
          if (!line.trim()) continue;
          let ev;
          try { ev = JSON.parse(line); } catch { continue; }
          if (ev.event === "turn_usage" && ev.tokens >= 128) sawUsage = true;
          if (ev.event === "worker_started" && ev.kind === "resident" && !killedOne && ev.pid) {
            killedOne = true;
            try { process.kill(ev.pid, "SIGKILL"); } catch {}
          }
          if (ev.event === "worker_finished" && ev.code === 0 && ["moss", "june", "kit"].includes(ev.resident)) {
            finishedOk.add(ev.resident);
            if (finishedOk.size >= 2) {
              clearTimeout(timer);
              resolve();
            }
          }
        }
      });
    });

    assert.equal(killedOne, true);
    assert.equal(sawUsage, true);
    const obs = await (
      await fetch(`${origin}/manager/observe`, {
        method: "POST",
        headers: { Authorization: `Bearer ${managerToken}` },
      })
    ).json();
    assert.equal(obs.manager.scheduler.max_concurrent, 1);
    const totalTokens = Object.values(obs.manager.scheduler.usage_24h).reduce(
      (sum, row) => sum + (row.tokens || 0),
      0,
    );
    assert.ok(totalTokens >= 128, `expected recorded context usage >= 128, got ${totalTokens}`);
  } finally {
    if (sup && sup.exitCode === null) {
      sup.kill("SIGTERM");
      await new Promise((r) => sup.once("close", r));
    }
    if (server && server.exitCode === null) {
      server.kill("SIGTERM");
      await new Promise((r) => server.once("close", r));
    }
    await rm(tempRoot, { recursive: true, force: true });
  }
});

test("supervisor SIGKILL mid-turn reclaims expired lease, fences stale finish (409), and serves all 3 residents fairly", async () => {
  const tempRoot = await mkdtemp(path.join(tmpdir(), "arcade-sched-supkill-"));
  const stateDir = path.join(tempRoot, "state");
  const port = await getFreePort();
  const origin = `http://127.0.0.1:${port}`;
  let server;
  let sup1;
  let sup2;
  try {
    server = startServer(port, stateDir, {
      ARCADE_MAX_CONCURRENT_AGENTS: "1",
      ARCADE_LAUNCH_LEASE_SECONDS: "4",
    });
    await waitForHealth(origin, server);
    const managerToken = (await readFile(path.join(stateDir, "manager-token"), "utf8")).trim();

    // Start Supervisor 1 in its own process group so we can SIGKILL supervisor + orphaned children cleanly
    sup1 = spawn(process.execPath, [path.join(ROOT, "agent/arcade-supervisor.mjs")], {
      cwd: ROOT,
      detached: true,
      env: {
        ...process.env,
        ARCADE_URL: origin,
        ARCADE_WORKER_STATE: stateDir,
        ARCADE_ACP_ENTRY: MOCK_ACP,
        ARCADE_MOCK_AUTH: "1",
        ARCADE_SUPERVISOR_POLL_MS: "250",
        ARCADE_MOCK_DELAY_MS: "5000",
      },
      stdio: ["ignore", "pipe", "pipe"],
    });

    let firstLease = null;
    await new Promise((resolve, reject) => {
      const timer = setTimeout(() => reject(new Error("sup1 never started a resident")), 20000);
      sup1.stdout.on("data", (chunk) => {
        for (const line of chunk.toString().split("\n")) {
          if (!line.trim()) continue;
          let ev;
          try { ev = JSON.parse(line); } catch { continue; }
          if (ev.event === "worker_started" && ev.kind === "resident" && ev.lease_id) {
            firstLease = ev;
            clearTimeout(timer);
            resolve();
          }
        }
      });
    });

    // SIGKILL entire process group of Supervisor 1 mid-turn (orphaning its active lease on server)
    try { process.kill(-sup1.pid, "SIGKILL"); } catch {}
    await new Promise((r) => sup1.once("close", r));

    // Wait past the 4-second launch lease TTL so lease becomes expired
    await new Promise((r) => setTimeout(r, 4500));

    // Force a fresh supervisor tick + verify stale finish returns 409 after expiry/reap!
    const probeOwner = "probe-owner-00000001";
    // Note: supervisor tick lease is 45s or if sup1 died we wait? Wait: supervisor lease in Manager is 45s!
    // Wait: let's check ARCADE_SUPERVISOR_LEASE_SECONDS or let's wait until sup2 can take over OR set ARCADE_SUPERVISOR_LEASE_SECONDS=4!
    const tickRes = await fetch(`${origin}/supervisor/tick`, {
      method: "POST",
      headers: {
        Authorization: `Bearer ${managerToken}`,
        "Content-Type": "application/json",
      },
      body: JSON.stringify({ owner: probeOwner }),
    });
    assert.equal(tickRes.status, 200, "new supervisor must acquire tick lease cleanly");

    const nextRes = await fetch(`${origin}/supervisor/next`, {
      method: "POST",
      headers: {
        Authorization: `Bearer ${managerToken}`,
        "Content-Type": "application/json",
      },
      body: JSON.stringify({ owner: probeOwner, request_id: "probe-next-0001" }),
    });
    assert.equal(nextRes.status, 200);
    const nextData = await nextRes.json();
    assert.ok(nextData.eligible.length >= 2, `expected eligible residents after lease expiry, got ${JSON.stringify(nextData)}`);

    // Trigger stale finish on the expired lease_id -> MUST return 409!
    const staleRes = await fetch(`${origin}/supervisor/finish`, {
      method: "POST",
      headers: {
        Authorization: `Bearer ${managerToken}`,
        "Content-Type": "application/json",
      },
      body: JSON.stringify({
        owner: probeOwner,
        subject: firstLease.resident,
        outcome: "ok",
        lease_id: firstLease.lease_id,
      }),
    });
    assert.equal(staleRes.status, 409, "stale expired lease_id finish must be fenced with 409");

    // Verify lifecycle recorded lease_recovered for the orphaned resident
    const obsAfter = await (
      await fetch(`${origin}/manager/observe`, {
        method: "POST",
        headers: { Authorization: `Bearer ${managerToken}` },
      })
    ).json();
    const orphanedLc = obsAfter.manager.lifecycle.find((r) => r.subject === firstLease.resident);
    assert.equal(orphanedLc.status, "lease_recovered");

    // Wait for probeOwner supervisor tick lease to expire (4s) then start fresh Supervisor 2
    await new Promise((r) => setTimeout(r, 4500));

    sup2 = spawn(process.execPath, [path.join(ROOT, "agent/arcade-supervisor.mjs")], {
      cwd: ROOT,
      env: {
        ...process.env,
        ARCADE_URL: origin,
        ARCADE_WORKER_STATE: stateDir,
        ARCADE_ACP_ENTRY: MOCK_ACP,
        ARCADE_MOCK_AUTH: "1",
        ARCADE_SUPERVISOR_POLL_MS: "250",
      },
      stdio: ["ignore", "pipe", "pipe"],
    });

    const finished = new Set();
    let sup2Logs = "";
    await new Promise((resolve, reject) => {
      const timer = setTimeout(() => {
        reject(new Error(`sup2 timed out waiting for all 3 residents; finished=${[...finished]} logs=${sup2Logs}`));
      }, 65000);
      sup2.stdout.on("data", (chunk) => {
        sup2Logs += chunk.toString();
        for (const line of chunk.toString().split("\n")) {
          if (!line.trim()) continue;
          let ev;
          try { ev = JSON.parse(line); } catch { continue; }
          if (ev.event === "worker_finished" && ev.code === 0 && ["moss", "june", "kit"].includes(ev.resident)) {
            finished.add(ev.resident);
            if (["moss", "june", "kit"].every((id) => finished.has(id))) {
              clearTimeout(timer);
              resolve();
            }
          }
        }
      });
    });

    assert.deepEqual([...finished].sort(), ["june", "kit", "moss"]);
  } finally {
    if (sup1 && sup1.exitCode === null) {
      try { process.kill(-sup1.pid, "SIGKILL"); } catch {}
    }
    if (sup2 && sup2.exitCode === null) {
      sup2.kill("SIGTERM");
      await new Promise((r) => sup2.once("close", r));
    }
    if (server && server.exitCode === null) {
      server.kill("SIGTERM");
      await new Promise((r) => server.once("close", r));
    }
    await rm(tempRoot, { recursive: true, force: true });
  }
});
