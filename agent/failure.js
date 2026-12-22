// Provider-neutral lifecycle categories. Never expose diagnostic strings publicly.
export function classifyFailure(error) {
  const message = String(error?.message || error).toLowerCase();
  if (/usage limit|quota|rate.limit|too many requests|429|usage cap|credits|limit reached/.test(message)) return "provider_limit";
  if (/provider|overloaded|503|502|timeout|timed out|connection.*closed/.test(message)) return "provider_error";
  return "runtime_error";
}
