// Compare timestamps from the same server clock; browser wall clocks may differ.
export function eventAge(state, at, now = performance.now()) {
  const received = state.received_at ?? now;
  const server = state.server_time ?? Date.now() / 1000;
  return Math.max(0, server - at + Math.max(0, now - received) / 1000);
}
export function receiptLabel(status) {
  return {pending:'Waiting for a response.', answered:'Answered.', dismissed:'Closed without a reply.'}[status] || 'Recorded.';
}
