import { mountFiles } from "./files.js";
import { mountInspector } from "./inspector.js";

export function mountPanes(root, { dev, chatId, display, copyButton, showPane, revisit }) {
  // Keep IDs and paths in this document.
  const steps = [{ chat: { id: null }, depth: 0 }];
  const base = Date.now();
  if (!history.state?.settingsDepth) history.replaceState({ chatStep: base }, "");
  let position = 0;
  let navigating = false;
  let pendingStep, notice;
  const files = mountFiles(root, chatId, {
    showPane, onOpen: () => visit({ files: true }), onFile: file => visit({ file }), back, unavailable,
  });
  const inspector = dev ? mountInspector(root, {
    display, copyButton, showPane, onInspect: turn => visit({ turn }), back,
  }) : null;

  // Entries from before a reload lead to this page's first chat.
  function entry() {
    const index = history.state?.chatStep - base;
    return steps[index] ? index : 0;
  }

  function render(next) {
    const previous = steps[position];
    const step = steps[next];
    const inFiles = step.files || step.file;
    if (files.panel.open && !inFiles) files.close(true);
    position = next;
    const turn = inFiles ? steps[next - (step.file ? 2 : 1)]?.turn : step.turn;
    if (!turn) inspector?.close(!inFiles);
    else if (!inspector.open(turn) && !inFiles) {
      if (previous === steps[next - 1] && steps[next + 1]?.files) return go(1);
      return unavailable();
    }
    if (inFiles) files.open(step.file, previous.chat === step.chat && previous.file, notice);
    notice = null;
  }

  function push(step) {
    history.pushState({ chatStep: base + position + 1, paneDepth: step.depth }, "");
    steps.splice(position + 1, Infinity, step);
  }

  function visit(step) {
    if (navigating || entry() !== position) return;
    if (history.state?.htmlPreview) {
      pendingStep = step;
      go(0);
      return;
    }
    const here = steps[position];
    if (step.turn && here.turn) {
      here.turn = step.turn;
      inspector.open(step.turn);
      return;
    }
    push({ ...step, chat: here.chat, depth: here.depth + 1 });
    render(position + 1);
  }

  function go(delta) {
    const distance = delta - (history.state?.settingsDepth ?? history.state?.htmlPreview ?? 0);
    if (!distance || navigating) return;
    const returning = files.stopPreview();
    if (returning) {
      returning.then(() => go(delta));
      return;
    }
    navigating = true;
    history.go(distance);
  }

  function unavailable(message) {
    steps[position].missing = true;
    notice = message;
    back();
  }

  function back(all = false) {
    if (steps[position].depth) go(all ? -steps[position].depth : -1);
  }

  async function startChat(id) {
    await files.stopPreview();
    if (history.state?.settingsDepth || history.state?.htmlPreview) {
      const returned = new Promise(resolve => window.addEventListener("popstate", () => resolve(), { once: true }));
      go(0);
      await returned;
    }
    if (steps[position].chat.id === id) return;
    push({ chat: { id }, depth: 0 });
    position++;
  }

  window.addEventListener("popstate", async function sync() {
    const { state } = history;
    navigating = false;
    const step = pendingStep;
    pendingStep = null;
    if (state?.settingsDepth) return;
    const next = entry();
    const target = steps[next];
    if (target.missing && next > position && steps[next + 1]) return go(1);
    if (target.chat !== steps[position].chat) {
      const result = await revisit(target.chat.id);
      if (entry() !== next || result == null) return;
      if (result === "removed") {
        const direction = Math.sign(next - position);
        let skip = next + direction;
        while (steps[skip]?.chat.id === target.chat.id) skip += direction;
        if (skip < 0) {
          // Leave a way back to the previous site if the first chat was deleted.
          steps[0].chat = { id: null };
          return next ? go(-next) : sync();
        }
        go((steps[skip] ? skip : position) - next);
        return;
      }
      if (!result) return go(position - next);
    }
    if (next !== position) render(next);
    if (step && files.panel.open && !state?.htmlPreview) visit(step);
  });

  function reset({ keepFiles = false } = {}) {
    pendingStep = null;
    files.stopPreview();
    inspector?.close();
    if (!keepFiles) files.reset();
    else if (files.panel.open) go(0);
    else back(true);
  }

  return { files, inspector, back, reset, startChat, identify(id) { steps[position].chat.id = id; } };
}
