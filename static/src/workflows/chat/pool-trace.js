function tracePanel(label, exchanges, render) {
  const details = document.createElement("details");
  details.className = "pool-trace";
  const summary = document.createElement("summary");
  summary.textContent = `${label} · ${exchanges.length} ${exchanges.length === 1 ? "round" : "rounds"}`;
  details.append(summary);
  for (const [index, exchange] of exchanges.entries()) {
    const heading = document.createElement("div");
    heading.textContent = `Round ${index + 1}`;
    details.append(heading, ...render(exchange));
  }
  return details;
}

function rawText(text) {
  const pre = document.createElement("pre");
  pre.textContent = text;
  return pre;
}

function responseRound({ http_status, response_lines, metrics = {} }) {
  const values = [
    [metrics.engine_prompt_tokens, "input"],
    [metrics.engine_cached_prompt_tokens, "cached"],
    [metrics.engine_output_tokens, "output"],
    [metrics.engine_reasoning_tokens, "reasoning"],
  ].filter(([value]) => Number.isInteger(value) && value >= 0)
    .map(([value, label]) => `${value.toLocaleString()} ${label}`);
  if (Number.isFinite(metrics.pool_total_wall_ms) && metrics.pool_total_wall_ms >= 0) {
    values.push(`${(metrics.pool_total_wall_ms / 1000).toLocaleString(undefined, { maximumFractionDigits: 2 })} s in pool`);
  }
  const raw = document.createElement("details");
  const summary = document.createElement("summary");
  const status = http_status === null ? "No HTTP response" : `HTTP ${http_status}`;
  summary.textContent = `Raw response · ${status}`;
  raw.append(summary, rawText(response_lines.join("\n")));
  if (!values.length) return [raw];

  const usage = document.createElement("div");
  usage.textContent = values.join(" · ");
  return [usage, raw];
}

export function appendPoolTrace(reply, exchanges) {
  if (!exchanges.length) return;
  reply.content.before(tracePanel("llm-pool request", exchanges, ({ request }) => {
    return [rawText(JSON.stringify(JSON.parse(request), null, 2))];
  }));
  reply.content.after(tracePanel("llm-pool response", exchanges, responseRound));
  reply.hasPoolTrace = true;
}
