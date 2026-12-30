#!/usr/bin/env node
// Deterministic offline ACP agent driving real stdio MCP tools at $0 cost.
import { spawn } from "node:child_process";
import { randomUUID } from "node:crypto";
import readline from "node:readline";
import { Readable, Writable } from "node:stream";
import {
  AgentSideConnection,
  ndJsonStream,
  PROTOCOL_VERSION,
} from "@agentclientprotocol/sdk";

const allClients = new Set();
function closeAllClients() {
  for (const c of allClients) c.close();
  allClients.clear();
}
process.on("SIGTERM", () => {
  closeAllClients();
  process.exit(0);
});
process.stdin.on("end", closeAllClients);

function openMcpClient(spec) {
  const env = { ...process.env };
  for (const item of spec.env || []) env[item.name] = item.value;
  const child = spawn(spec.command, spec.args || [], { env, stdio: ["pipe", "pipe", "pipe"] });
  let nextId = 1;
  const pending = new Map();
  readline.createInterface({ input: child.stdout, crlfDelay: Infinity }).on("line", (line) => {
    let msg;
    try { msg = JSON.parse(line); } catch { return; }
    const waiter = pending.get(msg.id);
    if (!waiter) return;
    pending.delete(msg.id);
    if (msg.error || msg.result?.isError) {
      waiter.reject(new Error(msg.error?.message || msg.result?.content?.[0]?.text || "MCP error"));
    } else waiter.resolve(msg.result);
  });
  child.on("exit", () => {
    for (const w of pending.values()) w.reject(new Error("MCP server exited"));
    pending.clear();
  });
  const client = {
    name: spec.name,
    rpc: (method, params = {}) =>
      new Promise((resolve, reject) => {
        const id = nextId++;
        pending.set(id, { resolve, reject });
        child.stdin.write(JSON.stringify({ jsonrpc: "2.0", id, method, params }) + "\n");
      }),
    close: () => {
      try { child.stdin.end(); child.kill("SIGTERM"); } catch {}
    },
  };
  allClients.add(client);
  return client;
}

function defaultMockModel() {
  return (process.env.ARCADE_MODEL || "").trim() || "mock-arcade-model";
}

function makeConfigOptions(model = defaultMockModel(), effort = "low") {
  return [
    { id: "model", name: "Model", category: "model", type: "select", currentValue: model,
      options: [{ value: model, name: model }] },
    { id: "reasoning_effort", name: "Reasoning Effort", category: "thought_level", type: "select",
      currentValue: effort, options: [{ value: "low", name: "low" }, { value: "medium", name: "medium" }] },
  ];
}

const sessions = new Map();

async function invokeTool(conn, sessionId, mcp, tool, args = {}) {
  const toolCallId = "call-" + randomUUID();
  await conn.sessionUpdate({
    sessionId,
    update: {
      sessionUpdate: "tool_call",
      toolCallId,
      title: `${mcp.name}:${tool}`,
      kind: "execute",
      status: "pending",
      rawInput: { server: mcp.name, tool, arguments: args },
    },
  });
  const perm = await conn.requestPermission({
    sessionId,
    toolCall: { toolCallId, title: `${mcp.name}:${tool}`, rawInput: { server: mcp.name, tool } },
    _meta: { is_mcp_tool_approval: true },
    options: [
      { kind: "allow_once", name: "Allow once", optionId: "allow-once" },
      { kind: "reject_once", name: "Reject", optionId: "reject-once" },
    ],
  });
  if (perm.outcome?.outcome !== "selected" || perm.outcome.optionId !== "allow-once") {
    throw new Error(`Permission denied for ${mcp.name}:${tool}`);
  }
  const result = await mcp.rpc("tools/call", { name: tool, arguments: args });
  await conn.sessionUpdate({
    sessionId,
    update: { sessionUpdate: "tool_call_update", toolCallId, status: "completed" },
  });
  return result;
}

async function runResidentTurn(conn, sessionId, mcp) {
  await invokeTool(conn, sessionId, mcp, "read_manual", {});
  let obs = JSON.parse((await invokeTool(conn, sessionId, mcp, "observe", {})).content[0].text);
  for (const item of obs.inbox?.messages || []) {
    if (String(item.text || "").includes("[dismiss]")) {
      await invokeTool(conn, sessionId, mcp, "dismiss", { message_id: item.id });
    } else {
      await invokeTool(conn, sessionId, mcp, "reply", {
        message_id: item.id,
        text: `Playing ${obs.game} at frame ${obs.frame_seq}; checkpoint saved.`,
      });
    }
  }
  for (const peer of obs.peer_inbox || []) {
    await invokeTool(conn, sessionId, mcp, "ack_peer", { message_id: peer.id });
  }
  if (process.env.ARCADE_MOCK_SCENARIO === "full_tools") {
    await invokeTool(conn, sessionId, mcp, "talk_to", {
      recipient: "june",
      text: "Cabinet handoff check from deterministic mock resident.",
    });
    await invokeTool(conn, sessionId, mcp, "move", { destination: "lounge" });
    const free = (obs.available_games || []).find((g) => !g.occupant && g.id !== "tobu-tobu-girl-deluxe");
    if (free) {
      const switched = await invokeTool(conn, sessionId, mcp, "choose_game", { game_id: free.id });
      obs = JSON.parse(switched.content[1].text);
    } else {
      await invokeTool(conn, sessionId, mcp, "move", { destination: "cabinet" });
      obs = JSON.parse((await invokeTool(conn, sessionId, mcp, "observe", {})).content[0].text);
    }
    await invokeTool(conn, sessionId, mcp, "say", { text: `Testing ${obs.game} in offline mode.` });
  } else if (obs.world?.location !== "cabinet") {
    await invokeTool(conn, sessionId, mcp, "move", { destination: "cabinet" });
    obs = JSON.parse((await invokeTool(conn, sessionId, mcp, "observe", {})).content[0].text);
  }
  const seqRes = await invokeTool(conn, sessionId, mcp, "act_sequence", {
    expected_seq: obs.frame_seq,
    steps: [{ buttons: ["start"], frames: 18 }, { buttons: ["right"], frames: 18 }],
  });
  const afterSeq = JSON.parse(seqRes.content[1].text);
  await invokeTool(conn, sessionId, mcp, "act", {
    expected_seq: afterSeq.frame_seq,
    buttons: ["a"],
    frames: 12,
  });
}

async function runManagerTurn(conn, sessionId, mcp) {
  const world = JSON.parse((await invokeTool(conn, sessionId, mcp, "observe_world", {})).content[0].text);
  const mossGoal = (world.manager?.goals || []).find((g) => g.resident === "moss");
  await invokeTool(conn, sessionId, mcp, "set_resident_goal", {
    request_id: "mock-goal-" + randomUUID().slice(0, 12),
    resident: "moss",
    expected_revision: mossGoal ? mossGoal.revision : 0,
    goal: "Advance past the opening stage using two-step input plans and reply to visitors.",
    reason: `Observed Moss at seq=${world.players?.moss?.seq ?? 0} on ${world.players?.moss?.game_id ?? "cabinet"}.`,
  });
  const kitMode = (world.manager?.desired || []).find((d) => d.resident === "kit");
  await invokeTool(conn, sessionId, mcp, "set_resident_mode", {
    resident: "kit",
    mode: "running",
    expected_revision: kitMode ? kitMode.revision : 0,
  });
}

async function attachMcps(mcpServers = []) {
  const mcps = new Map();
  for (const s of mcpServers) {
    const client = openMcpClient(s);
    await client.rpc("initialize", { protocolVersion: "2024-11-05", capabilities: {} });
    await client.rpc("tools/list", {});
    mcps.set(s.name, client);
  }
  return mcps;
}

new AgentSideConnection((conn) => ({
  async initialize() {
    return { protocolVersion: PROTOCOL_VERSION, agentInfo: { name: "mock-acp-agent", version: "0.1.0" },
      agentCapabilities: { loadSession: true } };
  },
  async newSession({ mcpServers = [] }) {
    const sessionId = "mock-session-" + randomUUID();
    const state = { configOptions: makeConfigOptions(), mcps: await attachMcps(mcpServers) };
    sessions.set(sessionId, state);
    return { sessionId, configOptions: state.configOptions };
  },
  async loadSession({ sessionId, mcpServers = [] }) {
    const state = { configOptions: makeConfigOptions(), mcps: await attachMcps(mcpServers) };
    sessions.set(sessionId, state);
    return { configOptions: state.configOptions };
  },
  async setSessionConfigOption({ sessionId, configId, value }) {
    const state = sessions.get(sessionId);
    for (const opt of state.configOptions) if (opt.id === configId) opt.currentValue = value;
    return { configOptions: state.configOptions };
  },
  async prompt({ sessionId }) {
    try {
      const state = sessions.get(sessionId);
      const delayMs = Number(process.env.ARCADE_MOCK_DELAY_MS || 0);
      if (Number.isFinite(delayMs) && delayMs > 0) {
        await new Promise((resolve) => setTimeout(resolve, delayMs));
      }
      if (state.mcps.has("arcade")) await runResidentTurn(conn, sessionId, state.mcps.get("arcade"));
      else if (state.mcps.has("manager")) await runManagerTurn(conn, sessionId, state.mcps.get("manager"));
      const used = Math.max(0, Math.round(Number(process.env.ARCADE_MOCK_USAGE_USED || 128)));
      await conn.sessionUpdate({
        sessionId,
        update: { sessionUpdate: "usage_update", size: 256, used },
      });
      await conn.sessionUpdate({
        sessionId,
        update: { sessionUpdate: "agent_message_chunk", content: { type: "text", text: "Checkpoint complete.\n" } },
      });
      return { stopReason: "end_turn" };
    } catch (err) {
      process.stderr.write(String(err?.stack || err) + "\n");
      throw err;
    }
  },
  async cancel() {},
}), ndJsonStream(Writable.toWeb(process.stdout), Readable.toWeb(process.stdin)));
