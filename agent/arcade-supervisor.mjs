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
const sessionTokenBudget = String(
  process.env.ARCADE_SESSION_TOKEN_BUDGET || "100000",
);
const owner = randomUUID();
const token = (
  await readFile(path.join(STATE, "manager-token"), "utf8")
).trim();
const children = new Map(),
  retryAt = new Map(),
  failures = new Map(),
  pendingReserveIds = new Map();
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
  for (const entry of children.values()) entry.child.kill("SIGTERM");
}
process.on("SIGINT", stop);
process.on("SIGTERM", stop);

async function renewActiveLeases() {
  for (const [id, entry] of children.entries()) {
    if (!entry.lease_id || !entry.epoch) continue;
    try {
      await post("/supervisor/heartbeat", {
        owner,
        lease_id: entry.lease_id,
        epoch: entry.epoch,
      });
    } catch (error) {
      if (error.status === 409) {
        log("lease_fenced", { resident: id, lease_id: entry.lease_id });
        entry.child.kill("SIGTERM");
      } else {
        throw error;
      }
    }
  }
}

async function launch(id, kind) {
  if (stopped || children.has(id) || Date.now() < (retryAt.get(id) || 0))
    return;
  const requestId = pendingReserveIds.get(id) || randomUUID();
  pendingReserveIds.set(id, requestId);
  let reservation;
  try {
    reservation = await post("/supervisor/reserve", {
      owner,
      request_id: requestId,
      kind,
      subject: id,
    });
    pendingReserveIds.delete(id);
    if (!reservation.reserved) {
      const delaySec = Number.isFinite(reservation.retry_after)
        ? Math.max(1, Math.min(60, reservation.retry_after))
        : 10;
      retryAt.set(id, Date.now() + delaySec * 1000);
      return;
    }
  } catch (error) {
    if (error.status === 409) {
      pendingReserveIds.delete(id);
      retryAt.set(id, Date.now() + 60000);
      return;
    }
    // Preserve pendingReserveIds[id] across timeout/network failure so retry is idempotent.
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
      ARCADE_SESSION_TOKEN_BUDGET: sessionTokenBudget,
    },
    stdio: ["ignore", "pipe", "pipe"],
  });
  const entry = {
    child,
    kind,
    lease_id: reservation.lease_id || null,
    epoch: reservation.epoch || null,
    tokens_used: 0,
    turns_used: 1,
  };
  children.set(id, entry);

  // Children emit bounded supervisor events only; native transcripts remain private.
  let stdoutLine = "";
  child.stdout.on("data", (chunk) => {
    process.stdout.write(chunk);
    stdoutLine = (stdoutLine + chunk.toString()).slice(-8192);
    const lines = stdoutLine.split("\n");
    stdoutLine = lines.pop();
    for (const line of lines) {
      try {
        const event = JSON.parse(line);
        if (event.event === "turn_usage") {
          if (Number.isInteger(event.tokens) && event.tokens >= 0) {
            entry.tokens_used = Math.max(entry.tokens_used, event.tokens);
          }
          if (Number.isInteger(event.turns) && event.turns >= 0) {
            entry.turns_used = Math.max(1, event.turns);
          }
        }
      } catch {
        /* Ignore non-JSON lines */
      }
    }
  });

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
        if (
          ["provider_limit", "provider_error", "runtime_error"].includes(
            event.failure_kind,
          )
        )
          failureKind = event.failure_kind;
      } catch {
        /* Native diagnostic text is never published as lifecycle state. */
      }
    }
  });

  child.on("error", (error) =>
    log("worker_spawn_error", { resident: id, message: error.message }),
  );
  child.on("close", (code) => {
    children.delete(id);
    const payload = {
      owner,
      subject: id,
      outcome: code === 0 ? "ok" : failureKind,
      tokens_used: entry.tokens_used,
      turns_used: code === 0 ? entry.turns_used : 0,
    };
    if (entry.lease_id) payload.lease_id = entry.lease_id;
    post("/supervisor/finish", payload).catch(() =>
      log("lifecycle_report_deferred", { resident: id }),
    );
    const count = code === 0 ? 0 : (failures.get(id) || 0) + 1;
    failures.set(id, count);
    retryAt.set(
      id,
      Date.now() + Math.min(300000, 5000 * 2 ** Math.min(count, 6)),
    );
    log("worker_finished", {
      resident: id,
      code,
      lease_id: entry.lease_id,
      tokens_used: entry.tokens_used,
      retry_seconds: Math.min(300, 5 * 2 ** Math.min(count, 6)),
    });
  });
  log("worker_started", {
    resident: id,
    kind,
    pid: child.pid,
    lease_id: entry.lease_id,
    epoch: entry.epoch,
  });
}

try {
  while (!stopped) {
    try {
      await post("/supervisor/tick", { owner });
      await renewActiveLeases();
      const world = await post("/manager/observe");
      for (const desired of world.manager.desired) {
        if (desired.mode === "paused") {
          children.get(desired.resident)?.child.kill("SIGTERM");
        }
      }
      const plan = await post("/supervisor/next", {
        owner,
        request_id: randomUUID(),
      });
      const slots = Number.isInteger(plan.slots_available)
        ? plan.slots_available
        : 0;
      let launched = 0;
      for (const candidate of plan.eligible || []) {
        if (launched >= slots) break;
        const active = world.players[candidate.subject]?.controller_active;
        // Existing leases may belong to a prior process; never double-launch over them.
        if (!active && !children.has(candidate.subject)) {
          await launch(candidate.subject, "resident");
          if (children.has(candidate.subject)) launched++;
        }
      }
      if (!children.has("manager")) {
        await launch("manager", "manager");
      }
    } catch (error) {
      log("gateway_unavailable", { reason: error.message });
      // Fail closed. Existing worker cleanup or lease expiry pauses each emulator.
      for (const entry of children.values()) entry.child.kill("SIGTERM");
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
  for (const entry of children.values()) entry.child.kill("SIGKILL");
}
