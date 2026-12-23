import readline from "node:readline";
const origin = process.env.ARCADE_URL || "http://127.0.0.1:8790";
if (new URL(origin).hostname !== "127.0.0.1")
  throw new Error("Local gateway required.");
const tools = [
  {
    name: "set_resident_mode",
    description:
      "Tell the world supervisor to run/resume or pause a resident. Observe desired revision first. The supervisor reconciles this request; receipt is desired state, not proof that a process started.",
    inputSchema: {
      type: "object",
      properties: {
        resident: { type: "string", enum: ["moss", "june", "kit"] },
        mode: { type: "string", enum: ["running", "paused"] },
        expected_revision: { type: "integer", minimum: 0 },
      },
      required: ["resident", "mode", "expected_revision"],
      additionalProperties: false,
    },
  },
  {
    name: "observe_world",
    description:
      "Inspect installed residents, actual game activity, pending public conversations and durable manager goals. Uninstalled workers and games are unavailable.",
    inputSchema: {
      type: "object",
      properties: {},
      additionalProperties: false,
    },
  },
  {
    name: "set_resident_goal",
    description:
      "Persist a goal for an installed resident, with an evidence-based reason. Reuse the same request_id on retry; first observe the current revision (zero if absent). This changes a goal, not worker execution. At most 48 changes per rolling day.",
    inputSchema: {
      type: "object",
      properties: {
        request_id: { type: "string", minLength: 8, maxLength: 80 },
        resident: { type: "string", enum: ["moss", "june", "kit"] },
        expected_revision: { type: "integer", minimum: 0 },
        goal: { type: "string", minLength: 1, maxLength: 600 },
        reason: { type: "string", minLength: 1, maxLength: 600 },
      },
      required: [
        "request_id",
        "resident",
        "expected_revision",
        "goal",
        "reason",
      ],
      additionalProperties: false,
    },
  },
];
async function dispatch(method, params) {
  if (method === "initialize")
    return {
      protocolVersion: "2024-11-05",
      capabilities: { tools: {} },
      serverInfo: { name: "after-hours-manager", version: "0.1.0" },
    };
  if (method === "ping") return {};
  if (method === "tools/list") return { tools };
  if (method !== "tools/call") throw new Error("Unknown method");
  const route = {
    observe_world: "observe",
    set_resident_mode: "mode",
    set_resident_goal: "goal",
  }[params.name];
  if (!route) throw new Error("Unknown tool");
  const response = await fetch(origin + "/manager/" + route, {
    method: "POST",
    headers: {
      "Content-Type": "application/json",
      Authorization: "Bearer " + process.env.ARCADE_MANAGER_TOKEN,
    },
    body: JSON.stringify(params.arguments || {}),
    signal: AbortSignal.timeout(10000),
  });
  if (!response.ok)
    throw new Error("Manager operation rejected: " + response.status);
  return {
    content: [{ type: "text", text: JSON.stringify(await response.json()) }],
  };
}
// Serialize every request. Parallel model tool calls cannot race emulator state.
let queue = Promise.resolve();
for await (const line of readline.createInterface({
  input: process.stdin,
  crlfDelay: Infinity,
})) {
  if (line.length > 16384) continue;
  let msg;
  try {
    msg = JSON.parse(line);
  } catch {
    continue;
  }
  if (msg.id === undefined) continue;
  queue = queue.then(async () => {
    try {
      const result = await dispatch(msg.method, msg.params || {});
      process.stdout.write(
        JSON.stringify({ jsonrpc: "2.0", id: msg.id, result }) + "\n",
      );
    } catch (error) {
      process.stdout.write(
        JSON.stringify({
          jsonrpc: "2.0",
          id: msg.id,
          result: {
            isError: true,
            content: [{ type: "text", text: error.message }],
          },
        }) + "\n",
      );
    }
  });
}
await queue;
