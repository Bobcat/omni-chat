import { poolTraces } from "./pool-trace.js";
import { getTurn } from "../../api-client.js";
import { modelLabel, reasoningLabel } from "./model-picker.js";

function element(tag, value = "", className = "") {
  const node = document.createElement(tag);
  node.className = className;
  node.textContent = value;
  return node;
}

function section(title, text, kind) {
  const details = element("details", "", kind);
  details.append(element("summary", title), element("pre", text));
  return details;
}

function readableArguments({ name, arguments: value }) {
  try {
    const data = JSON.parse(value);
    if (name === "bash" && typeof data?.command === "string" && Object.keys(data).length === 1) return data.command;
    return JSON.stringify(data, null, 2);
  } catch {
    return value;
  }
}

function resultText(content) {
  if (!content.startsWith("{")) return content;
  const { stdout, stderr, ...rest } = JSON.parse(content);
  const metadata = Object.keys(rest).length && JSON.stringify(rest, null, 2);
  return [stdout, stderr && `stderr\n${stderr}`, metadata].filter(Boolean).join("\n\n") || "No output";
}

function showCall(call, tool, result, rounds) {
  const labels = [call.function.name, tool ? tool.outcome ?? "interrupted" : call.id];
  if (tool?.truncated) labels.push("output shortened");
  const row = section(labels.join(" · "), readableArguments(call.function), "turn-tool");
  if (!tool) return row;
  const facts = [call.id];
  if (tool.wait_ms != null) facts.push(`Wait ${tool.wait_ms} ms`);
  if (tool.run_ms != null) facts.push(`Run ${tool.run_ms} ms`);
  if (tool.files) facts.push(`Files ${tool.files}`);
  row.append(element("small", facts.join(" · ")));
  if (tool.query) row.append(element("p", tool.query));
  if (tool.fetch) {
    const { user_turn, source, search_call_id, fetch_id, hops } = tool.fetch;
    const query = search_call_id && rounds.flatMap(step => step.tools ?? [])
      .find(entry => entry.call_id === search_call_id)?.query;
    row.append(element("p", user_turn ? `User message · Turn ${user_turn}`
      : `Web search · Source ${source} · ${query ?? search_call_id}`));
    if (fetch_id) row.append(element("small", `Fetch ID · ${fetch_id}`));
    for (const hop of hops ?? []) {
      row.append(element("p", [`${hop.scheme}://${hop.host}`, hop.peer, hop.status].filter(Boolean).join(" · ")));
    }
  }
  if (tool.error) row.append(element("p", tool.error));
  if (result) row.append(section("Tool result", resultText(result.content)));
  else row.append(element("p", "No result recorded"));
  return row;
}

function showUsage(metrics = {}) {
  const count = key => metrics[key]?.toLocaleString() ?? "Unknown";
  const usage = [`Input ${count("engine_prompt_tokens")}`, `Cached ${count("engine_cached_prompt_tokens")}`,
    `Output ${count("engine_output_tokens")}`, `Window ${count("engine_context_window")}`,
    metrics.pool_total_wall_ms == null ? "Time Unknown" : `Time ${count("pool_total_wall_ms")} ms`];
  return section(usage.join(" · "), JSON.stringify(metrics, null, 2), "turn-usage");
}

function showModel(body, display, request, mode, state) {
  const model = element("strong", modelLabel(request.model, display));
  model.title = request.model;
  const status = element("span", state, "turn-status");
  status.dataset.status = state;
  const thinking = reasoningLabel(request.reasoning_effort ?? request.thinking) ?? "Default";
  body.append(status, model, element("small", `History mode · ${mode === "auto" ? "Auto (compaction)" : mode}   /   Thinking · ${thinking}`));
}

function showTranscript(access, transcript) {
  const reason = { server: "server", profile: "profile", no_eligible_tools: "no eligible tools", too_large: "over 8 MiB" };
  const state = transcript?.state;
  const parts = ["chat.json access", access == null ? "Unknown" : access ? "On" : "Off"];
  if (state === "available") parts.push("Available", `${transcript.bytes.toLocaleString()} bytes`);
  else if (state === "nothing_omitted") parts.push("Nothing omitted");
  else if (reason[state]) parts.push("Unavailable", reason[state]);
  return element("small", parts.join(" · "), "turn-transcript");
}

function showRoundDetails(body, { image, selection_error }) {
  if (selection_error) body.append(element("small", `History selection failed · ${selection_error.replaceAll("_", " ")}`));
  if (image) body.append(element("small",
    `Image · ${image.call_id} · up to ${image.token_bound.toLocaleString()} tokens`, "turn-transcript"));
}

function showExchange({ request, response, metadata, prompt_text }, side, display, expanded) {
  const body = element("div", "", "turn-body");
  if (!request) return side === "prompt" ? showPrompt() : element("p", "Trace gap · This round was not captured.");
  showModel(body, display, request, metadata.mode, metadata.state);
  body.append(showTranscript(metadata.transcript_access, metadata.transcript));
  showRoundDetails(body, metadata);
  if (metadata.error_code) body.append(element("p", metadata.error_code.replaceAll("_", " ")));
  body.append(showUsage(response?.metrics));
  if (side === "prompt") {
    body.append(showPrompt(prompt_text, expanded));
    return body;
  }
  if (side === "response") {
    if (!response) body.append(element("p", "No model output received"));
    else {
      if (response.finish_reason) body.append(element("small", `Finish · ${response.finish_reason}`));
      if (response.reasoning_text) body.append(section("Reasoning", response.reasoning_text, "turn-reasoning"));
      if (response.output_text) body.append(element("strong", "Assistant", "turn-assistant"), element("p", response.output_text));
      for (const call of response.tool_calls ?? []) body.append(showCall(call));
    }
    return body;
  }
  const { instructions, tools = [], messages, model, ...settings } = request;
  for (const [label, value, key] of [
    ["System prompt", instructions, "prompt"], [`Tools (${tools.length})`, JSON.stringify(tools, null, 2), "tools"],
    ["Model settings", JSON.stringify(settings, null, 2), "settings"],
  ]) {
    const row = section(label, value);
    row.open = expanded[key] ?? false;
    row.ontoggle = () => { expanded[key] = row.open; };
    body.append(row);
  }
  const history = metadata.history_messages;
  if (history) {
    const earlier = element("details");
    const past = messages.slice(0, history);
    const count = past.filter(m => m.role === "user").length;
    earlier.append(element("summary", `Earlier turns (${count})`));
    earlier.addEventListener("toggle", () => {
      for (const message of past) earlier.append(showMessage(message));
    }, { once: true });
    body.append(earlier);
  }
  for (let i = history; i < messages.length; i++) body.append(showMessage(messages[i], i === history));
  return body;
}

function showPrompt(text, expanded) {
  if (!text) return element("p", "Rendered prompt unavailable for this round");
  const body = element("div", "", "turn-prompt");
  const wrap = element("input");
  wrap.type = "checkbox";
  wrap.checked = expanded.wrap ?? true;
  wrap.onchange = () => { expanded.wrap = wrap.checked; };
  const label = element("label");
  label.append(wrap, "Wrap lines");
  body.append(label, element("strong", "Rendered prompt · vLLM"),
    element("small", "Template output before tokenization. Counts above come from the engine."), element("pre", text));
  return body;
}

function showMessage({ role, content, reasoning_content, tool_calls, tool_call_id }, first = false) {
  const block = element("section");
  if (role === "tool") {
    block.append(section(`Tool · ${tool_call_id}`, resultText(content), "turn-tool"));
    return block;
  }
  const kind = role === "system" && first ? "context" : role;
  const label = kind === "context" ? "Context · system" : role[0].toUpperCase() + role.slice(1);
  block.append(element("strong", label, `turn-${kind}`));
  if (reasoning_content) block.append(section("Reasoning", reasoning_content, "turn-reasoning"));
  if (content) block.append(element("p", content));
  for (const call of tool_calls ?? []) block.append(showCall(call));
  return block;
}

function showRound(step, { messages, transcript_access, rounds }) {
  const block = element("section");
  const heading = element("h3", `Round ${step.number}`);
  heading.append(element("small", [step.status.replaceAll("_", " "), step.finish_reason?.replaceAll("_", " ")].filter(Boolean).join(" · ")));
  block.dataset.round = step.number;
  block.append(heading, showTranscript(transcript_access, step.transcript), showUsage(step.metrics));
  showRoundDetails(block, step);
  if (step.reasoning) {
    const { head, tail, original_bytes } = step.reasoning;
    const gap = original_bytes - new TextEncoder().encode(head + tail).length;
    const reasoning = section(gap ? "Reasoning · shortened" : "Reasoning", head, "turn-reasoning");
    if (gap) reasoning.append(element("small", `${gap.toLocaleString()} bytes omitted`), element("pre", tail));
    block.append(reasoning);
  }
  const assistant = messages[step.assistant_message];
  if (assistant?.content) block.append(element("strong", "Assistant", "turn-assistant"), element("p", assistant.content));
  const results = new Map();
  for (let i = step.assistant_message + 1; messages[i]?.role === "tool"; i++) {
    results.set(messages[i].tool_call_id, messages[i]);
  }
  for (const [index, call] of (assistant?.tool_calls ?? []).entries()) {
    block.append(showCall(call, step.tools[index], results.get(call.id), rounds));
  }
  return block;
}

function showTurn(turn, display) {
  const body = element("div", "", "turn-body");
  showModel(body, display, turn, turn.mode, turn.status);
  const date = element("small", new Date(turn.created_at).toLocaleString());
  date.title = turn.created_at;
  body.append(date);
  if (turn.placeholder_from > 0) body.append(element("small", `History cut at turns[${turn.placeholder_from}]`));
  if (turn.selection?.positions.length) body.append(element("small", `Kept turns[${turn.selection.positions.join(", ")}]`));
  if (Number.isInteger(turn.full_from)) body.append(element("small", `Full from turns[${turn.full_from}]`));
  if (turn.error_code) body.append(element("p", turn.error_code.replaceAll("_", " ")));
  const question = element("section");
  question.append(element("strong", "User", "turn-user"), element("p", turn.messages[0].content));
  for (const name of turn.uploads) question.append(element("small", name));
  body.append(question);
  for (const step of turn.rounds) body.append(showRound(step, turn));
  return body;
}

export function mountInspector(root, { display, copyButton, showPane, onInspect, back }) {
  const panel = root.querySelector("#inspector");
  const close = panel.querySelector(".pane-close");
  const rounds = panel.querySelector(".turn-rounds");
  const [prev, next] = rounds.querySelectorAll("button");
  const views = panel.querySelector(".turn-views");
  const tabs = views.querySelectorAll("button");
  const scroll = panel.querySelector(".turn-scroll");
  const actions = panel.querySelector("footer");
  const raw = actions.querySelector("button");
  const download = actions.querySelector("a");
  const traces = poolTraces();
  let selected, pending, exchanges, expanded, side, index;

  function clearView() {
    pending?.abort();
    scroll.replaceChildren();
    actions.hidden = true;
    actions.replaceChildren(raw, download);
    raw.onclick = download.onclick = null;
    raw.setAttribute("aria-pressed", "false");
    if (download.href) URL.revokeObjectURL(download.href);
    download.removeAttribute("href");
  }

  function clear(restoreFocus = false) {
    clearView();
    selected?.button.setAttribute("aria-expanded", "false");
    panel.close();
    if (restoreFocus) selected?.button.focus();
    selected = exchanges = null;
  }

  function refreshExport() {
    if (download.protocol === "blob:") URL.revokeObjectURL(download.href);
    download.href = "#";
  }

  async function show(view) {
    clearView();
    side = view;
    selected.turn.side = side;
    selected.turn.index = index;
    const saved = side === "turn";
    const exchange = exchanges?.[index];
    for (const tab of tabs) tab.setAttribute("aria-pressed", String(tab.value === side));
    scroll.setAttribute("aria-label", saved ? "Saved turn" : side);
    rounds.hidden = saved || !exchange || exchanges.length === 1;
    prev.disabled = !index;
    next.disabled = index + 1 === exchanges?.length;
    rounds.querySelector("span").textContent = rounds.hidden ? "" : `Round ${index + 1}/${exchanges.length}`;
    let json, body;
    if (saved) {
      scroll.replaceChildren(element("p", "Loading turn…"));
      pending = new AbortController();
      const { signal } = pending;
      try {
        const { turnId } = selected.button.parentElement.dataset;
        json = await getTurn(selected.turn.chatId, turnId, signal);
        if (signal.aborted) return;
        body = showTurn(JSON.parse(json), display());
      } catch (error) {
        if (!signal.aborted) scroll.textContent = error.status === 404 ? "This turn is no longer available." : "Could not load this turn.";
        return;
      }
    } else {
      body = showExchange(exchange, side, display(), expanded);
      if (side !== "prompt") json = JSON.stringify(exchange[side], null, 2);
      else if (exchange.prompt_text) download.before(copyButton("Copy prompt", exchange.prompt_text));
    }
    if (!exchanges) body.prepend(element("small", "Trace unavailable"));
    else if (!selected.button.parentElement.dataset.turnId) body.prepend(element("small", "Not saved"));
    scroll.replaceChildren(body);
    scroll.scrollTo(0, 0);
    if (saved && index) body.querySelector(`[data-round="${index + 1}"]`)?.scrollIntoView({ block: "start" });
    raw.hidden = side === "prompt";
    raw.disabled = !json;
    raw.onclick = () => {
      const showRaw = raw.getAttribute("aria-pressed") !== "true";
      raw.setAttribute("aria-pressed", String(showRaw));
      scroll.replaceChildren(showRaw ? element("pre", json) : body);
      scroll.scrollTop = 0;
    };
    if (json) download.before(copyButton("Copy JSON", json));
    download.download = saved ? "turn.json" : "trace.json";
    download.textContent = saved ? "Download JSON" : "Download trace.json";
    refreshExport();
    download.onclick = () => {
      if (download.protocol === "blob:") return;
      const data = saved ? json : JSON.stringify({ exchanges });
      download.href = URL.createObjectURL(new Blob([data], { type: "application/json" }));
    };
    actions.hidden = false;
  }

  function inspect(turn) {
    if (turn === selected?.turn) return true;
    clear();
    const buttons = [...root.querySelectorAll(".inspect-turn")];
    const button = buttons.find(item => turn.id ? item.parentElement.dataset.turnId === turn.id : item === turn.live.deref());
    if (!button) return false;
    selected = { turn, button };
    button.setAttribute("aria-expanded", "true");
    const number = buttons.indexOf(button) + 1;
    panel.querySelector("#turn-number").textContent = `Turn ${number}`;
    exchanges = traces.get(button.parentElement);
    const saved = Boolean(button.parentElement.dataset.turnId);
    for (const tab of tabs) tab.disabled = tab.value === "turn" ? !saved : !exchanges;
    showPane(panel);
    close.focus({ preventScroll: true });
    button.scrollIntoView({ block: "nearest" });
    index = turn.index ?? 0;
    expanded = {};
    if (saved && !exchanges?.some(exchange => exchange.request)) show("turn");
    else if (exchanges) show(turn.side ?? "request");
    else {
      rounds.hidden = true;
      for (const tab of tabs) tab.setAttribute("aria-pressed", "false");
      scroll.textContent = "Inspection unavailable.";
    }
    return true;
  }

  for (const tab of tabs) tab.onclick = () => show(tab.value);
  prev.onclick = () => { index--; show(side); };
  next.onclick = () => { index++; show(side); };
  panel.oncancel = close.onclick = event => {
    event.preventDefault();
    back(!panel.matches(":modal"));
  };

  function add(message, chatId) {
    const button = element("button", "", "inspect-turn");
    button.type = "button";
    button.innerHTML = `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor"
      stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
      <path d="M20.5 8.5V6A2.5 2.5 0 0 0 18 3.5H6A2.5 2.5 0 0 0 3.5 6v8A2.5 2.5 0 0 0 6 16.5h.5v4l3.5-3.2"/>
      <circle cx="15.8" cy="14.3" r="3.9"/>
      <path d="m18.7 17.2 2.8 2.8"/>
    </svg>`;
    button.title = "Inspect";
    button.setAttribute("aria-label", "Inspect");
    button.setAttribute("aria-controls", panel.id);
    button.setAttribute("aria-expanded", "false");
    button.onclick = () => onInspect({ chatId, id: message.dataset.turnId, live: new WeakRef(button) });
    message.append(button);
  }
  return {
    add,
    open: inspect,
    record(message, event) {
      if (!traces.record(message, event, selected?.button.parentElement) || side === "turn") return;
      if (side === "prompt" && !exchanges[index].prompt_text) show(side);
      else refreshExport();
    },
    keepInterrupted: traces.keepInterrupted,
    close: clear,
    reset(messages) {
      clear();
      const remaining = messages && new Map(Array.from(messages.querySelectorAll("[data-turn-id]"),
        node => [node.dataset.turnId, node]));
      traces.clear(remaining);
    },
  };
}
