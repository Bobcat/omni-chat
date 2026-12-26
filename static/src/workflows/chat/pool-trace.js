const MAX_BYTES = 16 * 1024 * 1024;

// A message element belongs to one POST, including recovery by request ID.
export function poolTraces() {
  const traces = new Map();
  let bytes = 0;

  function record(message, { round, exchange, reuse }, selected) {
    const trace = traces.get(message) ?? { exchanges: [], bytes: 0 };
    const list = trace.exchanges;
    if (round < list.length || list[round - 1]?.request) return;
    while (list.length < round) list.push({ round: list.length + 1, metadata: { state: "gap" } });
    traces.set(message, trace);
    if (!exchange || exchange.round !== round) return;
    if (reuse != null) {
      const prefix = list[round - 2]?.request?.messages;
      if (!prefix || prefix.length !== reuse) return;
      exchange.request.messages = prefix.concat(exchange.request.messages);
    }
    const size = new TextEncoder().encode(JSON.stringify(exchange)).length;
    for (const [key, older] of traces) {
      if (bytes + size <= MAX_BYTES) break;
      if (key === selected || key === message) continue;
      bytes -= older.bytes;
      traces.delete(key);
    }
    if (bytes + size > MAX_BYTES) return;
    list[round - 1] = exchange;
    trace.bytes += size;
    bytes += size;
  }

  return {
    record,
    get: message => traces.get(message)?.exchanges,
    keepInterrupted(message) {
      if (traces.get(message)?.exchanges.some(e => e.request)) return true;
      traces.delete(message);
      return false;
    },
    clear(remaining) {
      // A redraw can give an earlier saved turn a new message element.
      for (const [message, trace] of [...traces]) {
        traces.delete(message);
        const next = remaining?.get(message.dataset.turnId);
        if (next) traces.set(next, trace);
        else bytes -= trace.bytes;
      }
    },
  };
}
