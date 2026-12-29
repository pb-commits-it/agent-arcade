#!/usr/bin/env node
// Compatibility boundary for codex-acp 1.10: preserve the explicitly requested tier
// on native turn/start, where that adapter otherwise sends null. No model/tool changes.
import { spawn } from "node:child_process";
import readline from "node:readline";
import { accessSync, appendFileSync, constants as fsConstants, statSync } from "node:fs";
import path from "node:path";

const SERVICE_TIER_RE = /^[a-z0-9_-]{1,32}$/;

function lookupOnPath(binaryName, pathEnv = process.env.PATH || "") {
  const name = String(binaryName || "").trim();
  if (!name || name.includes("/") || name.includes("\\")) return null;
  for (const dir of String(pathEnv || "").split(path.delimiter)) {
    if (!dir) continue;
    const candidate = path.join(dir, name);
    try {
      const info = statSync(candidate);
      if (!info.isFile()) continue;
      accessSync(candidate, fsConstants.X_OK);
      return candidate;
    } catch {}
  }
  return null;
}

const tier = (process.env.ARCADE_SERVICE_TIER || "").trim();
if (!SERVICE_TIER_RE.test(tier))
  throw new Error("Unsupported explicit service tier");
const native =
  (
    process.env.ARCADE_NATIVE_CLI ||
    process.env.ARCADE_NATIVE_CODEX ||
    process.env.ARCADE_ACP_CLI ||
    process.env.ARCADE_CODEX_PATH ||
    ""
  ).trim() || lookupOnPath(process.env.ARCADE_ACP_BIN, process.env.PATH || "");
if (!native)
  throw new Error(
    "Native ACP CLI is not configured; set ARCADE_NATIVE_CLI, ARCADE_NATIVE_CODEX, ARCADE_ACP_CLI, or ARCADE_ACP_BIN.",
  );
const child = spawn(native, process.argv.slice(2), {
  stdio: ["pipe", "pipe", "pipe"],
});
child.stderr.pipe(process.stderr);
child.on("error", () => {
  process.exitCode = 1;
});
child.on("exit", (code) => {
  process.exitCode = code ?? 1;
});
for (const signal of ["SIGTERM", "SIGINT"])
  process.on(signal, () => child.kill(signal));
function audit(value) {
  if (process.env.ARCADE_TIER_AUDIT)
    appendFileSync(
      process.env.ARCADE_TIER_AUDIT,
      JSON.stringify({ ...value, at: new Date().toISOString() }) + "\n",
      { mode: 0o600 },
    );
}
const turns = new Set();
readline
  .createInterface({ input: process.stdin, crlfDelay: Infinity })
  .on("line", (line) => {
    try {
      const msg = JSON.parse(line);
      if (msg.method === "turn/start") {
        msg.params = { ...msg.params, serviceTier: tier };
        turns.add(msg.id);
        audit({ event: "tier_requested", request_id: msg.id, tier });
        line = JSON.stringify(msg);
      }
    } catch {}
    child.stdin.write(line + "\n");
  })
  .on("close", () => child.stdin.end());
readline
  .createInterface({ input: child.stdout, crlfDelay: Infinity })
  .on("line", (line) => {
    try {
      const msg = JSON.parse(line);
      if (turns.has(msg.id)) {
        audit({
          event: msg.error ? "tier_request_rejected" : "native_turn_started",
          request_id: msg.id,
          error_code: msg.error?.code,
        });
        turns.delete(msg.id);
      }
      const reported =
        msg.params?.serviceTier ??
        msg.result?.serviceTier ??
        msg.params?.response?.service_tier;
      if (reported)
        audit({ event: "tier_reported", tier: reported, method: msg.method });
    } catch {}
    process.stdout.write(line + "\n");
  });
