import test from "node:test";
import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { chmod, mkdtemp, readFile, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";

import * as runtimeMod from "../agent/runtime.mjs";

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const TIER_WRAPPER = path.join(ROOT, "agent/codex-service-tier.mjs");
const MOCK_ACP = path.join(ROOT, "tests/mock-acp-agent.mjs");

function runSubprocess(scriptPath, env, stdinText = "") {
  return new Promise((resolve, reject) => {
    const child = spawn(process.execPath, [scriptPath], {
      cwd: ROOT,
      env,
      stdio: ["pipe", "pipe", "pipe"],
    });
    let stdout = "";
    let stderr = "";
    const timer = setTimeout(() => {
      child.kill("SIGKILL");
      reject(new Error(`Subprocess timed out: ${scriptPath}`));
    }, 15000);
    child.stdout.on("data", (c) => {
      stdout += c.toString();
    });
    child.stderr.on("data", (c) => {
      stderr += c.toString();
    });
    child.on("close", (code) => {
      clearTimeout(timer);
      resolve({ code, stdout, stderr });
    });
    child.stdin.end(stdinText);
  });
}

test("resolveRuntimeConfig defaults neutrally and respects ARCADE_MODEL and ARCADE_SERVICE_TIER", () => {
  assert.equal(typeof runtimeMod.resolveRuntimeConfig, "function");
  const liveDefault = runtimeMod.resolveRuntimeConfig({}, {});
  assert.equal(liveDefault.model, "");
  assert.equal(liveDefault.serviceTier, null);

  const mockDefault = runtimeMod.resolveRuntimeConfig({}, { ARCADE_MOCK_AUTH: "1" });
  assert.equal(mockDefault.model, "mock-arcade-model");
  assert.equal(mockDefault.serviceTier, null);

  const configured = runtimeMod.resolveRuntimeConfig(
    {},
    { ARCADE_MODEL: "custom-model-1", ARCADE_SERVICE_TIER: "priority" },
  );
  assert.equal(configured.model, "custom-model-1");
  assert.equal(configured.serviceTier, "priority");

  assert.throws(
    () => runtimeMod.resolveRuntimeConfig({}, { ARCADE_SERVICE_TIER: "BAD TIER!" }),
    /service tier/i,
  );
});

test("resolveAcpCli avoids macOS fallbacks and honors ARCADE_ACP_CLI, ARCADE_CODEX_PATH, and PATH lookup", async () => {
  assert.equal(typeof runtimeMod.resolveAcpCli, "function");
  assert.equal(runtimeMod.resolveAcpCli({ PATH: "" }), null);

  assert.equal(
    runtimeMod.resolveAcpCli({
      ARCADE_ACP_CLI: "/custom/acp-cli",
      ARCADE_CODEX_PATH: "/legacy/cli",
    }),
    "/custom/acp-cli",
  );
  assert.equal(
    runtimeMod.resolveAcpCli({ ARCADE_CODEX_PATH: "/legacy/cli" }),
    "/legacy/cli",
  );

  const tempBin = await mkdtemp(path.join(tmpdir(), "arcade-bin-"));
  try {
    const fakeBin = path.join(tempBin, "fake-acp-cli");
    await writeFile(fakeBin, "#!/bin/sh\nexit 0\n");
    await chmod(fakeBin, 0o755);
    assert.equal(
      runtimeMod.resolveAcpCli({ ARCADE_ACP_BIN: "fake-acp-cli", PATH: tempBin }),
      fakeBin,
    );
    assert.equal(
      runtimeMod.resolveAcpCli({ ARCADE_ACP_BIN: "missing-acp-cli", PATH: tempBin }),
      null,
    );
  } finally {
    await rm(tempBin, { recursive: true, force: true });
  }
});

test("codex-service-tier fails closed without native CLI config or with invalid tier", async () => {
  const missingCli = await runSubprocess(TIER_WRAPPER, {
    PATH: process.env.PATH || "/usr/bin:/bin",
    ARCADE_SERVICE_TIER: "priority",
  });
  assert.notEqual(missingCli.code, 0);
  assert.match(missingCli.stderr, /Native ACP CLI is not configured/i);

  const badTier = await runSubprocess(TIER_WRAPPER, {
    PATH: process.env.PATH || "/usr/bin:/bin",
    ARCADE_SERVICE_TIER: "INVALID TIER",
    ARCADE_NATIVE_CLI: process.execPath,
  });
  assert.notEqual(badTier.code, 0);
  assert.match(badTier.stderr, /Unsupported explicit service tier/i);
});

test("codex-service-tier injects valid custom serviceTier and writes audit log using ARCADE_NATIVE_CLI", async () => {
  const tempDir = await mkdtemp(path.join(tmpdir(), "arcade-tier-"));
  try {
    const stubPath = path.join(tempDir, "echo-cli.mjs");
    const auditPath = path.join(tempDir, "tier-audit.jsonl");
    await writeFile(
      stubPath,
      [
        `#!${process.execPath}`,
        'import readline from "node:readline";',
        "readline.createInterface({ input: process.stdin }).on('line', (line) => {",
        "  const msg = JSON.parse(line);",
        "  process.stdout.write(JSON.stringify({ id: msg.id, result: { serviceTier: msg.params?.serviceTier } }) + '\\n');",
        "});",
        "",
      ].join("\n"),
    );
    await chmod(stubPath, 0o755);

    const payload =
      JSON.stringify({ jsonrpc: "2.0", id: 7, method: "turn/start", params: {} }) + "\n";
    const res = await runSubprocess(
      TIER_WRAPPER,
      {
        PATH: process.env.PATH || "/usr/bin:/bin",
        ARCADE_SERVICE_TIER: "flex",
        ARCADE_NATIVE_CLI: stubPath,
        ARCADE_TIER_AUDIT: auditPath,
      },
      payload,
    );
    assert.equal(res.code, 0, res.stderr);
    const reply = JSON.parse(res.stdout.trim());
    assert.equal(reply.result.serviceTier, "flex");
    const auditLines = (await readFile(auditPath, "utf8")).trim().split("\n").map((l) => JSON.parse(l));
    assert.ok(auditLines.some((e) => e.event === "tier_requested" && e.tier === "flex"));
  } finally {
    await rm(tempDir, { recursive: true, force: true });
  }
});

test("openRuntime uses neutral mock default model and omits CODEX_PATH when serviceTier and CLI overrides are unset", async () => {
  const childEnvNoCli = runtimeMod.buildChildEnv({
    taskHome: "/tmp/task",
    privateRoot: "/tmp/priv",
    config: {},
    serviceTier: null,
    cliPath: null,
    env: { PATH: "/usr/bin:/bin", USER: "test" },
  });
  assert.equal("CODEX_PATH" in childEnvNoCli, false);
  const childEnvWithCli = runtimeMod.buildChildEnv({
    taskHome: "/tmp/task",
    privateRoot: "/tmp/priv",
    config: {},
    serviceTier: null,
    cliPath: "/custom/acp-cli",
    env: { PATH: "/usr/bin:/bin", USER: "test" },
  });
  assert.equal(childEnvWithCli.CODEX_PATH, "/custom/acp-cli");

  const tempState = await mkdtemp(path.join(tmpdir(), "arcade-rt-"));
  const saved = {
    ARCADE_MOCK_AUTH: process.env.ARCADE_MOCK_AUTH,
    ARCADE_ACP_ENTRY: process.env.ARCADE_ACP_ENTRY,
    ARCADE_MODEL: process.env.ARCADE_MODEL,
    ARCADE_SERVICE_TIER: process.env.ARCADE_SERVICE_TIER,
    ARCADE_ACP_CLI: process.env.ARCADE_ACP_CLI,
    ARCADE_CODEX_PATH: process.env.ARCADE_CODEX_PATH,
  };
  let rt;
  try {
    process.env.ARCADE_MOCK_AUTH = "1";
    process.env.ARCADE_ACP_ENTRY = MOCK_ACP;
    delete process.env.ARCADE_MODEL;
    delete process.env.ARCADE_SERVICE_TIER;
    delete process.env.ARCADE_ACP_CLI;
    delete process.env.ARCADE_CODEX_PATH;

    rt = await runtimeMod.openRuntime({ role: "probe", stateDir: tempState });
    const modelOpt = rt.options.find((x) => x.category === "model");
    assert.equal(modelOpt?.currentValue, "mock-arcade-model");
    assert.equal(rt.serviceTier, null);
  } finally {
    rt?.close();
    for (const [k, v] of Object.entries(saved)) {
      if (v === undefined) delete process.env[k];
      else process.env[k] = v;
    }
    await rm(tempState, { recursive: true, force: true });
  }
});

test("openRuntime accepts adapter default when model is empty and honors ARCADE_MODEL override", async () => {
  const tempState = await mkdtemp(path.join(tmpdir(), "arcade-rt2-"));
  const saved = {
    ARCADE_MOCK_AUTH: process.env.ARCADE_MOCK_AUTH,
    ARCADE_ACP_ENTRY: process.env.ARCADE_ACP_ENTRY,
    ARCADE_MODEL: process.env.ARCADE_MODEL,
    ARCADE_SERVICE_TIER: process.env.ARCADE_SERVICE_TIER,
  };
  let rt1;
  let rt2;
  try {
    process.env.ARCADE_MOCK_AUTH = "1";
    process.env.ARCADE_ACP_ENTRY = MOCK_ACP;
    delete process.env.ARCADE_SERVICE_TIER;

    delete process.env.ARCADE_MODEL;
    rt1 = await runtimeMod.openRuntime({ role: "probe", model: "", stateDir: tempState });
    assert.equal(
      rt1.options.find((x) => x.category === "model")?.currentValue,
      "mock-arcade-model",
    );
    rt1.close();
    rt1 = null;

    process.env.ARCADE_MODEL = "custom-mock-v2";
    rt2 = await runtimeMod.openRuntime({ role: "probe", stateDir: tempState });
    assert.equal(
      rt2.options.find((x) => x.category === "model")?.currentValue,
      "custom-mock-v2",
    );
  } finally {
    rt1?.close();
    rt2?.close();
    for (const [k, v] of Object.entries(saved)) {
      if (v === undefined) delete process.env[k];
      else process.env[k] = v;
    }
    await rm(tempState, { recursive: true, force: true });
  }
});
