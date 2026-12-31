const statusLabels = {
  waiting: "Waiting for sandbox…",
  started: "Running…",
  completed: "Done",
  failed: "Failed",
  cancelled: "Cancelled",
  interrupted: "Interrupted",
};

const runningLabels = {
  web_search: "Searching the web…",
  web_fetch: "Fetching a web resource…",
  bash: "Running Bash…",
};

function replyActivity(reply) {
  if (reply.activity) return reply.activity;
  const details = document.createElement("details");
  details.className = "tool-activity";
  details.dataset.phase = "done";
  details.dataset.empty = "";
  const summary = document.createElement("summary");
  summary.setAttribute("aria-disabled", "true");
  summary.addEventListener("click", (event) => {
    if (details.hasAttribute("data-empty")) event.preventDefault();
  });
  const row = document.createElement("span");
  row.className = "activity-row";
  const dots = document.createElement("span");
  dots.className = "activity-dots";
  dots.setAttribute("aria-hidden", "true");
  for (let index = 0; index < 4; index += 1) dots.append(document.createElement("i"));
  const label = document.createElement("span");
  label.setAttribute("aria-live", "polite");
  const elapsed = document.createElement("span");
  elapsed.className = "activity-elapsed";
  elapsed.setAttribute("aria-hidden", "true");
  const caption = document.createElement("span");
  caption.append(label, elapsed);
  const chevron = document.createElement("span");
  chevron.className = "activity-chevron";
  chevron.setAttribute("aria-hidden", "true");
  const preview = document.createElement("span");
  preview.className = "reasoning-preview";
  preview.setAttribute("aria-hidden", "true");
  preview.hidden = true;
  row.append(dots, caption, chevron);
  summary.append(row, preview);
  const timeline = document.createElement("div");
  timeline.className = "reply-timeline";
  details.append(summary, timeline);
  reply.content.before(details);
  reply.activity = {
    details, summary, label, elapsed, preview, timeline, calls: new Map(), rounds: new Map(),
    sources: new Map(),
  };
  return reply.activity;
}

function activityRound(activity, number) {
  if (activity.rounds.has(number)) return activity.rounds.get(number);
  const section = document.createElement("div");
  section.className = "reply-round";
  const round = { section, pending: "" };
  activity.rounds.set(number, round);
  activity.timeline.append(section);
  delete activity.details.dataset.empty;
  activity.summary.removeAttribute("aria-disabled");
  return round;
}

function toolRows(round) {
  if (round.rows) return round.rows;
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
  round.rows = table.createTBody();
  round.section.append(table);
  return round.rows;
}

export function hasReplyActivity(reply) {
  return Boolean(reply.activity?.thought || reply.activity?.rounds.size);
}

function renderActivity(activity) {
  const active = ["working", "thinking", "tool"].includes(activity.phase);
  const counts = [];
  const calls = [...activity.calls.values()];
  if (calls.length) counts.push(`${calls.length} ${calls.length === 1 ? "tool call" : "tool calls"}`);
  const failed = calls.filter((call) => call.status === "failed").length;
  if (failed) counts.push(`${failed} failed`);
  const running = calls.filter((call) => call.status === "started");
  const labels = {
    working: calls.some((call) => call.status === "waiting") ? statusLabels.waiting : "Working…",
    thinking: "Thinking…",
    tool: running.length === 1 ? runningLabels[running[0].name] ?? `Running ${running[0].label}…` : "Running tools…",
  };
  const label = active ? labels[activity.phase] : [
    activity.outcome || (calls.length ? "Activity" : "Reasoning"),
    activity.duration, ...counts,
  ].filter(Boolean).join(" · ");
  activity.details.dataset.phase = activity.phase ?? "done";
  activity.details.hidden = !active && !activity.outcome && !activity.thought && !activity.rounds.size;
  if (activity.label.textContent !== label) activity.label.textContent = label;
  activity.elapsed.hidden = !active;
  activity.preview.hidden = activity.phase !== "thinking" || !activity.preview.textContent;
}

export function startReplyActivity(reply, update) {
  const activity = replyActivity(reply);
  activity.update = update;
  activity.phase = "working";
  activity.startedAt = performance.now();
  activity.elapsed.textContent = " · 0 s";
  activity.clock = setInterval(() => {
    activity.elapsed.textContent = ` · ${elapsedSeconds(activity)} s`;
  }, 1000);
  renderActivity(activity);
}

function elapsedSeconds(activity) {
  return Math.floor((performance.now() - activity.startedAt) / 1000);
}

function flushReasoning(activity) {
  clearTimeout(activity.previewTimer);
  cancelAnimationFrame(activity.previewFrame);
  activity.previewTimer = activity.previewFrame = null;
  for (const round of activity.rounds.values()) {
    if (!round.pending) continue;
    round.reasoning.appendData(round.pending);
    round.pending = "";
  }
  const reasoning = activity.rounds.get(activity.number)?.reasoning?.data ?? "";
  const tail = reasoning.slice(-1000).trim();
  const last = tail.split(/\n+|(?<=[.!?])\s+/).filter(Boolean).at(-1) ?? "";
  activity.preview.textContent = last.length > 180 ? `…${last.slice(-180)}` : last;
  renderActivity(activity);
}

export function updateReplyActivity(reply, event) {
  const activity = reply.activity;
  if (event.type === "model_round") {
    activity.phase = "working";
    activity.number = event.round;
    activity.update(() => flushReasoning(activity));
  } else if (event.type === "reasoning_delta") {
    activity.number = event.round;
    activity.thought = true;
    if (activity.phase !== "thinking") {
      activity.phase = "thinking";
      activity.update(() => renderActivity(activity));
    }
    if (event.text) {
      const round = activityRound(activity, event.round);
      if (!round.reasoning) {
        const paragraph = document.createElement("p");
        paragraph.className = "reply-reasoning";
        round.reasoning = document.createTextNode("");
        paragraph.append(round.reasoning);
        round.section.prepend(paragraph);
      }
      round.pending += event.text;
      if (activity.previewTimer == null && activity.previewFrame == null) {
        activity.previewTimer = setTimeout(() => {
          activity.previewTimer = null;
          activity.previewFrame = requestAnimationFrame(() => activity.update(() => flushReasoning(activity)));
        }, 240);
      }
    }
  } else if (event.text.trim() && activity.phase !== "writing") {
    activity.phase = "writing";
    activity.update(() => flushReasoning(activity));
  }
}

export function finishReplyActivity(reply, outcome = "") {
  const activity = reply.activity;
  if (!activity) return;
  clearInterval(activity.clock);
  activity.clock = null;
  activity.phase = "done";
  activity.outcome = outcome;
  if (activity.startedAt != null) {
    const seconds = elapsedSeconds(activity);
    activity.duration = seconds ? `${seconds} s` : "<1 s";
  }
  flushReasoning(activity);
}

function appendSources(parent, sources, label, tag = "ol") {
  const list = document.createElement(tag);
  list.className = "message-sources";
  list.setAttribute("aria-label", label);
  for (const { number, title, url } of sources) {
    const item = document.createElement("li");
    if (tag === "ol" && Number.isInteger(number)) item.value = number;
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
  const sources = reply.activity?.sources;
  if (sources?.size) appendSources(reply.message, sources.values(), "Sources");
}

export function restoreToolCalls(reply, rows) {
  if (reply.activity) {
    for (const call of reply.activity.calls.values()) call.input.parentElement.remove();
    reply.activity.calls.clear();
    reply.activity.sources.clear();
  }
  for (const row of rows) updateToolCall(reply, row);
}

export function updateToolCall(reply, event) {
  const activity = replyActivity(reply);
  const { round = 1, id, name } = event;
  const key = `${round}:${id}`;
  let call = activity.calls.get(key);
  if (!call) {
    const row = toolRows(activityRound(activity, round)).insertRow();
    const label = name === "web_search" ? "Web search" : name === "web_fetch" ? "Web fetch" : name;
    row.insertCell().textContent = label;
    call = { round, id, name, label, input: row.insertCell(), statusCell: row.insertCell() };
    activity.calls.set(key, call);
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
    label = event.stopped ? "Failed · output limit" : "Output shortened";
  }
  if (event.exit_code != null) label += ` · exit ${event.exit_code}`;
  if (event.sources) {
    const sources = [];
    for (const { number, title, url } of event.sources) {
      let link;
      try {
        link = new URL(url);
      } catch {
        continue;
      }
      if (!["http:", "https:"].includes(link.protocol)) continue;
      const source = {
        number, title, url: link.href, site: link.hostname.replace(/^www\./, ""),
      };
      activity.sources.set(source.number, source);
      sources.push(source);
    }
    const count = sources.length;
    const search = call.name === "web_search";
    if (search) label = count ? `${count} ${count === 1 ? "result" : "results"}` : "No results";
    if (count) appendSources(call.details ?? call.input, sources, search ? "Search results" : "Source", "ul");
  }
  if (event.error) {
    const message = document.createElement("p");
    message.textContent = event.error;
    (call.details ?? call.input).append(message);
  }
  call.status = event.status;
  call.statusCell.textContent = label;

  if (activity.clock != null) {
    const running = [...activity.calls.values()].some((entry) => entry.status === "started");
    activity.phase = running ? "tool" : "working";
  }
  flushReasoning(activity);
}

export function interruptToolCalls(reply) {
  if (!reply.activity) return;
  for (const call of reply.activity.calls.values()) {
    if (call.status === "started" || call.status === "waiting") {
      updateToolCall(reply, { round: call.round, id: call.id, status: "interrupted" });
    }
  }
}
