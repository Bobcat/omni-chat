function tracePanel(label, exchanges, render) {
  const details = document.createElement("details");
  details.className = "pool-trace";
  const summary = document.createElement("summary");
  summary.textContent = `${label} · ${exchanges.length} ${exchanges.length === 1 ? "round" : "rounds"}`;
  details.append(summary);
  for (const [index, exchange] of exchanges.entries()) {
    const heading = document.createElement("div");
    heading.textContent = `Round ${index + 1}`;
    const pre = document.createElement("pre");
    pre.textContent = render(exchange);
    details.append(heading, pre);
  }
  return details;
}

export function appendPoolTrace(reply, exchanges) {
  if (!exchanges.length) return;
  reply.content.before(tracePanel("llm-pool request", exchanges, ({ request }) => {
    return JSON.stringify(JSON.parse(request), null, 2);
  }));
  reply.content.after(tracePanel("llm-pool response", exchanges, ({ http_status, response_lines }) => {
    const status = http_status === null ? "No HTTP response" : `HTTP ${http_status}`;
    return [status, ...response_lines].join("\n");
  }));
  reply.hasPoolTrace = true;
}
