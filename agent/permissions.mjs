// Correlation is mandatory: a prompt title or server-provided request alone is not authority.
export function arcadePermission(request, knownTools) {
  const input = knownTools.get(request.toolCall?.toolCallId);
  const choice = request.options?.find(
    (option) => option.kind === "allow_once",
  );
  if (
    request._meta?.is_mcp_tool_approval === true &&
    input?.server === "arcade" &&
    [
      "observe",
      "talk_to",
      "ack_peer",
      "choose_game",
      "act",
      "act_sequence",
      "say",
      "move",
      "read_manual",
      "reply",
      "dismiss",
    ].includes(input.tool) &&
    choice
  ) {
    return { outcome: { outcome: "selected", optionId: choice.optionId } };
  }
  return { outcome: { outcome: "cancelled" } };
}

export function managerPermission(request, knownTools) {
  const input = knownTools.get(request.toolCall?.toolCallId);
  const choice = request.options?.find(
    (option) => option.kind === "allow_once",
  );
  if (
    request._meta?.is_mcp_tool_approval === true &&
    input?.server === "manager" &&
    ["observe_world", "set_resident_goal", "set_resident_mode"].includes(
      input.tool,
    ) &&
    choice
  )
    return { outcome: { outcome: "selected", optionId: choice.optionId } };
  return { outcome: { outcome: "cancelled" } };
}
