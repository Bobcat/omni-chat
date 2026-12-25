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
    const field = name === "run_python" ? "code" : name === "bash" ? "command" : null;
    if (field && typeof data?.[field] === "string" && Object.keys(data).length === 1) return data[field];
    return JSON.stringify(data, null, 2);
  } catch {
    return value;
  }
}

function resultText(content) {
  const { stdout, stderr, ...rest } = JSON.parse(content);
  const metadata = Object.keys(rest).length && JSON.stringify(rest, null, 2);
  return [stdout, stderr && `stderr\n${stderr}`, metadata].filter(Boolean).join("\n\n") || "No output";
}

function showCall(call, tool, result) {
  const labels = [call.function.name, tool.outcome ?? "interrupted"];
  if (tool.truncated) labels.push("output shortened");
  const row = section(labels.join(" · "), readableArguments(call.function), "turn-tool");
  const facts = [call.id];
  if (tool.wait_ms != null) facts.push(`Wait ${tool.wait_ms} ms`);
  if (tool.run_ms != null) facts.push(`Run ${tool.run_ms} ms`);
  if (tool.files) facts.push(`Files ${tool.files}`);
  row.append(element("small", facts.join(" · ")));
  if (tool.query) row.append(element("p", tool.query));
  if (tool.error) row.append(element("p", tool.error));
  if (result) row.append(section("Tool result", resultText(result.content)));
  else row.append(element("p", "No result recorded"));
  return row;
}

function showRound(step, messages) {
  const block = element("section");
  const heading = element("h3", `Round ${step.number}`);
  heading.append(element("small", [step.status, step.finish_reason?.replaceAll("_", " ")].filter(Boolean).join(" · ")));
  block.append(heading);
  const metrics = step.metrics ?? {};
  const count = key => metrics[key]?.toLocaleString() ?? "Unknown";
  const usage = [`Input ${count("engine_prompt_tokens")}`, `Cached ${count("engine_cached_prompt_tokens")}`,
    `Output ${count("engine_output_tokens")}`];
  if (metrics.pool_total_wall_ms != null) usage.push(`${count("pool_total_wall_ms")} ms`);
  const summary = usage.join(" · ");
  block.append(step.metrics ? section(summary, JSON.stringify(metrics, null, 2), "turn-usage") : element("small", "Token counts · Unknown"));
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
    block.append(showCall(call, step.tools[index], results.get(call.id)));
  }
  return block;
}

function showTurn(turn, display) {
  const body = element("div", "", "turn-body");
  const model = element("strong", modelLabel(turn.model, display));
  model.title = turn.model;
  const date = element("small", new Date(turn.created_at).toLocaleString());
  date.title = turn.created_at;
  const status = element("span", turn.status, "turn-status");
  status.dataset.status = turn.status;
  const config = [`Tool history · ${turn.mode}`, `Thinking · ${reasoningLabel(turn.thinking) ?? "Default"}`];
  body.append(status, model, date, element("small", config.join("   /   ")));
  if (turn.error_code) body.append(element("p", turn.error_code.replaceAll("_", " ")));
  const question = element("section");
  question.append(element("strong", "User", "turn-user"), element("p", turn.messages[0].content));
  for (const name of turn.uploads) question.append(element("small", name));
  body.append(question);
  for (const step of turn.rounds) body.append(showRound(step, turn.messages));
  return body;
}

export function mountInspector(root, { display, mobile, copyButton }) {
  const panel = root.querySelector("#inspector");
  const close = panel.querySelector("header button");
  const scroll = panel.querySelector(".turn-scroll");
  const actions = panel.querySelector("footer");
  const raw = actions.querySelector("[aria-pressed]");
  const download = actions.querySelector("a");
  let selected, pending;

  function clear(restoreFocus = false) {
    pending?.abort();
    selected?.setAttribute("aria-expanded", "false");
    actions.replaceChildren(raw, download);
    raw.onclick = null;
    raw.setAttribute("aria-pressed", "false");
    if (download.href) URL.revokeObjectURL(download.href);
    download.removeAttribute("href");
    actions.hidden = panel.hidden = true;
    scroll.replaceChildren();
    if (restoreFocus) selected?.focus();
    selected = null;
  }

  async function inspect(button, chatId, turnId) {
    clear();
    selected = button;
    button.setAttribute("aria-expanded", "true");
    const number = [...root.querySelectorAll(".inspect-turn")].indexOf(button) + 1;
    panel.querySelector("#turn-number").textContent = `Turn ${number}`;
    scroll.replaceChildren(element("p", "Loading turn…"));
    panel.hidden = false;
    close.focus({ preventScroll: true });
    button.scrollIntoView({ block: "nearest" });
    pending = new AbortController();
    const { signal } = pending;
    try {
      const json = await getTurn(chatId, turnId, signal);
      if (signal.aborted) return;
      const body = showTurn(JSON.parse(json), display());
      scroll.replaceChildren(body);
      raw.onclick = () => {
        const showRaw = raw.getAttribute("aria-pressed") !== "true";
        raw.setAttribute("aria-pressed", String(showRaw));
        scroll.replaceChildren(showRaw ? element("pre", json) : body);
        scroll.scrollTop = 0;
      };
      download.before(copyButton("Copy JSON", json));
      download.href = URL.createObjectURL(new Blob([json], { type: "application/json" }));
      actions.hidden = false;
    } catch (error) {
      if (!signal.aborted) scroll.textContent = error.status === 404 ? "This turn is no longer available." : "Could not load this turn.";
    }
  }

  close.onclick = () => clear(true);
  document.addEventListener("keydown", event => {
    if (event.key !== "Escape" || event.defaultPrevented || event.isComposing) return;
    if (selected && !root.hidden && !document.querySelector("dialog[open]")) clear(true);
  });
  new ResizeObserver(([entry]) => {
    if (root.hidden) return;
    const fits = !mobile.matches && entry.contentRect.width >= 760;
    root.toggleAttribute("data-inspect", fits);
    if (!fits && selected) clear();
  }).observe(root);

  function add(message, chatId) {
    const button = element("button", "Inspect", "inspect-turn");
    button.type = "button";
    button.setAttribute("aria-controls", panel.id);
    button.setAttribute("aria-expanded", "false");
    button.onclick = () => inspect(button, chatId, message.dataset.turnId);
    message.append(button);
  }
  return { add, clear };
}
