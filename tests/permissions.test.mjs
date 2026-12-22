import test from "node:test";
import assert from "node:assert/strict";
import { arcadePermission, managerPermission } from "../agent/permissions.mjs";
const request = {
  toolCall: { toolCallId: "call-1" },
  _meta: { is_mcp_tool_approval: true },
  options: [
    { kind: "allow_once", optionId: "once" },
    { kind: "allow_always", optionId: "always" },
  ],
};
test("only correlated arcade capabilities receive one-call approval", () => {
  for (const tool of [
    "observe",
    "act_sequence",
    "talk_to",
    "ack_peer",
    "act",
    "say",
    "move",
    "read_manual",
    "reply",
    "dismiss",
  ])
    assert.equal(
      arcadePermission(
        request,
        new Map([["call-1", { server: "arcade", tool }]]),
      ).outcome.optionId,
      "once",
    );
  for (const input of [
    { server: "shell", tool: "act" },
    { server: "arcade", tool: "exec" },
    undefined,
  ])
    assert.equal(
      arcadePermission(request, new Map([["call-1", input]])).outcome.outcome,
      "cancelled",
    );
  assert.equal(
    arcadePermission(
      { ...request, _meta: {} },
      new Map([["call-1", { server: "arcade", tool: "act" }]]),
    ).outcome.outcome,
    "cancelled",
  );
  assert.equal(
    arcadePermission(
      { ...request, options: [{ kind: "allow_always", optionId: "always" }] },
      new Map([["call-1", { server: "arcade", tool: "act" }]]),
    ).outcome.outcome,
    "cancelled",
  );
});

test("manager capabilities cannot become player or host capabilities", () => {
  for (const tool of [
    "observe_world",
    "set_resident_goal",
    "set_resident_mode",
  ])
    assert.equal(
      managerPermission(
        request,
        new Map([["call-1", { server: "manager", tool }]]),
      ).outcome.optionId,
      "once",
    );
  for (const input of [
    { server: "manager", tool: "act" },
    { server: "arcade", tool: "set_resident_goal" },
    { server: "shell", tool: "exec" },
    undefined,
  ])
    assert.equal(
      managerPermission(request, new Map([["call-1", input]])).outcome.outcome,
      "cancelled",
    );
});
