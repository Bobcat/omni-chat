const statusLabels = {
  waiting: "Waiting for sandbox…",
  started: "Running…",
  completed: "Done",
  failed: "Failed",
  interrupted: "Interrupted",
};

function appendToolActivity(content) {
  const details = document.createElement("details");
  details.className = "tool-activity";
  const summary = document.createElement("summary");
  const table = document.createElement("table");
  table.setAttribute("aria-label", "Tool calls");
  const head = table.createTHead();
  head.className = "visually-hidden";
  const headings = head.insertRow();
  for (const title of ["Tool", "Input", "Status"]) {
    const heading = document.createElement("th");
    heading.scope = "col";
    heading.textContent = title;
    headings.append(heading);
  }
  const rows = table.createTBody();
  details.append(summary, table);
  content.before(details);
  return { summary, rows, calls: new Map() };
}

function appendSources(parent, sources, label, tag = "ol") {
  const list = document.createElement(tag);
  list.className = "message-sources";
  list.setAttribute("aria-label", label);
  for (const { title, url } of sources) {
    const item = document.createElement("li");
    const link = document.createElement("a");
    link.href = url;
    link.target = "_blank";
    link.rel = "noopener noreferrer";
    link.textContent = title;
    item.append(link);
    list.append(item);
  }
  parent.append(list);
}

export function appendReplySources(reply) {
  if (!reply.toolActivity) return;
  const sources = Array.from(reply.toolActivity.calls.values()).flatMap((call) => call.sources ?? []);
  if (sources.length) appendSources(reply.message, sources, "Sources");
}

export function updateToolCall(reply, event) {
  const activity = reply.toolActivity ??= appendToolActivity(reply.content);
  let call = activity.calls.get(event.id);
  if (!call) {
    const row = activity.rows.insertRow();
    row.insertCell().textContent = event.name === "web_search" ? "Web search" : event.name;
    call = { input: row.insertCell(), statusCell: row.insertCell() };
    activity.calls.set(event.id, call);
  }

  if (event.arguments) {
    const details = document.createElement("details");
    const summary = document.createElement("summary");
    summary.textContent = event.query ?? "Arguments";
    const pre = document.createElement("pre");
    const code = document.createElement("code");
    code.textContent = JSON.stringify({ name: event.name, arguments: event.arguments }, null, 2);
    pre.append(code);
    details.append(summary, pre);
    call.input.append(details);
    call.details = details;
  }

  let label = statusLabels[event.status];
  if (event.truncated) {
    label = event.stopped ? "Output shortened · stopped" : "Output shortened";
  }
  if (event.sources) {
    call.sources = event.sources;
    const count = event.sources.length;
    label = count ? `${count} ${count === 1 ? "result" : "results"}` : "No results";
    if (count) appendSources(call.details, event.sources, "Search results", "ul");
  }
  if (event.error) {
    const message = document.createElement("p");
    message.textContent = event.diagnostic ?? event.error;
    (call.details ?? call.input).append(message);
  }
  call.status = event.status;
  call.statusCell.textContent = label;

  const statuses = Array.from(activity.calls.values(), (entry) => entry.status);
  const count = activity.calls.size;
  const summary = [`Tool activity · ${count} ${count === 1 ? "call" : "calls"}`];
  const failed = statuses.filter((status) => status === "failed").length;
  if (statuses.includes("started")) summary.push(statusLabels.started);
  if (statuses.includes("waiting")) summary.push(statusLabels.waiting);
  if (failed) summary.push(`${failed} failed`);
  if (statuses.includes("interrupted")) summary.push(statusLabels.interrupted);
  activity.summary.textContent = summary.join(" · ");
}

export function interruptToolCalls(reply) {
  if (!reply.toolActivity) return;
  for (const [id, call] of reply.toolActivity.calls) {
    if (call.status === "started" || call.status === "waiting") {
      updateToolCall(reply, { id, status: "interrupted" });
    }
  }
}
