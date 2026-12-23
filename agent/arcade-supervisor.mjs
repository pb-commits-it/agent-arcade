// Persistent local world lifecycle. Model processes are bounded, identities are durable.
import { spawn } from "node:child_process";
import { readFile } from "node:fs/promises";
import { randomUUID } from "node:crypto";
import path from "node:path";
import { ROOT, STATE } from "./runtime.mjs";
const origin = process.env.ARCADE_URL || "http://127.0.0.1:8790";
if (new URL(origin).hostname !== "127.0.0.1")
  throw new Error("Local gateway required.");
const pollMs = Math.max(
  200,
  Math.min(60000, Number(process.env.ARCADE_SUPERVISOR_POLL_MS || 10000)),
);
const owner = randomUUID();
const token = (
  await readFile(path.join(STATE, "manager-token"), "utf8")
).trim();
const children = new Map(),
  retryAt = new Map(),
  failures = new Map();
let stopped = false;
async function post(route, body = {}) {
  const response = await fetch(origin + route, {
    method: "POST",
    headers: {
      Authorization: "Bearer " + token,
      "Content-Type": "application/json",
    },
    body: JSON.stringify(body),
    signal: AbortSignal.timeout(10000),
  });
  if (!response.ok) {
    const error = new Error(`Gateway ${route}: ${response.status}`);
    error.status = response.status;
    throw error;
  }
  return response.json();
}
function log(event, extra = {}) {
  console.log(
    JSON.stringify({ event, ...extra, at: new Date().toISOString() }),
  );
}
function stop() {
  stopped = true;
  for (const child of children.values()) child.kill("SIGTERM");
}
process.on("SIGINT", stop);
process.on("SIGTERM", stop);
async function launch(id, kind) {
  if (stopped || children.has(id) || Date.now() < (retryAt.get(id) || 0))
    return;
  try {
    const reservation = await post("/supervisor/reserve", {
      owner,
      request_id: randomUUID(),
      kind,
      subject: id,
    });
    if (!reservation.reserved) {
      // Use server-relative delay; host clocks need not agree.
      retryAt.set(id, Date.now() + 10000);
      return;
    }
  } catch (error) {
    if (error.status === 409) {
      retryAt.set(id, Date.now() + 60000);
      return;
    }
    throw error;
  }
  if (stopped) return;
  const command = kind === "manager" ? "manager-runner.mjs" : "runner.mjs";
  const child = spawn(process.execPath, [path.join(ROOT, "agent", command)], {
    cwd: ROOT,
    env: {
      ...process.env,
      ARCADE_RESIDENT: id,
      ARCADE_MAX_TURNS: "1",
      ARCADE_MAX_SECONDS: "300",
    },
    stdio: ["ignore", "pipe", "pipe"],
  });
  children.set(id, child);
  // Children emit bounded supervisor events only; native transcripts remain private.
  child.stdout.on("data", (chunk) => process.stdout.write(chunk));
  let failureKind = "runtime_error";
  let stderrLine = "";
  child.stderr.on("data", (chunk) => {
    process.stderr.write(chunk);
    stderrLine = (stderrLine + chunk.toString()).slice(-8192);
    const lines = stderrLine.split("\n");
    stderrLine = lines.pop();
    for (const line of lines) {
      try {
        const event = JSON.parse(line);
        if (["provider_limit", "provider_error", "runtime_error"].includes(event.failure_kind)) failureKind = event.failure_kind;
      } catch { /* Native diagnostic text is never published as lifecycle state. */ }
    }
  });
  child.on("error", (error) =>
    log("worker_spawn_error", { resident: id, message: error.message }),
  );
  child.on("close", (code) => {
    children.delete(id);
    post("/supervisor/finish", { owner, subject: id, outcome: code === 0 ? "ok" : failureKind })
      .catch(() => log("lifecycle_report_deferred", {resident: id}));
    const count = code === 0 ? 0 : (failures.get(id) || 0) + 1;
    failures.set(id, count);
    retryAt.set(
      id,
      Date.now() + Math.min(300000, 5000 * 2 ** Math.min(count, 6)),
    );
    log("worker_finished", {
      resident: id,
      code,
      retry_seconds: Math.min(300, 5 * 2 ** Math.min(count, 6)),
    });
  });
  log("worker_started", { resident: id, kind });
}
try {
  while (!stopped) {
    try {
    await post("/supervisor/tick", { owner });
    const world = await post("/manager/observe");
    for (const desired of world.manager.desired) {
      if (desired.mode === "paused") {
        children.get(desired.resident)?.kill("SIGTERM");
        continue;
      }
      const active = world.players[desired.resident]?.controller_active;
      // Existing leases may belong to a prior process; never double-launch over them.
      if (!active) await launch(desired.resident, "resident");
    }
    if (!children.has("manager")) {
      await launch("manager", "manager");
    }
    } catch (error) {
      log("gateway_unavailable", { reason: error.message });
      // Fail closed. Existing worker cleanup or lease expiry pauses each emulator.
      for (const child of children.values()) child.kill("SIGTERM");
    }
    await new Promise((resolve) => setTimeout(resolve, pollMs));
  }
} catch (error) {
  log("supervisor_stopped", { reason: error.message });
  process.exitCode = 1;
} finally {
  stop();
  // Reconcile normal worker shutdown before exiting. Expiring server lease fences a lost supervisor.
  const deadline = Date.now() + 20000;
  while (children.size && Date.now() < deadline)
    await new Promise((resolve) => setTimeout(resolve, 200));
  for (const child of children.values()) child.kill("SIGKILL");
}
