import { mountFiles } from "./files.js";
import { mountInspector } from "./inspector.js";

export function mountPanes(root, { dev, chatId, display, copyButton, showPane }) {
  // Only the depth goes into browser history. The current chat owns the selections.
  const steps = [{}];
  let depth = 0;
  const files = mountFiles(root, chatId, { showPane, onOpen: () => visit({ files: true }), back });
  const inspector = dev ? mountInspector(root, {
    display, copyButton, showPane, onInspect: turn => visit({ turn }), back,
  }) : null;

  function render(next) {
    const step = steps[next];
    if (steps[depth].files) files.close(true);
    depth = next;
    const turn = step.files ? steps[next - 1].turn : step.turn;
    if (turn) inspector.open(turn);
    else inspector?.close(!step.files);
    if (step.files) files.open();
  }

  function visit(step) {
    if (step.turn && steps[depth].turn) {
      steps[depth] = step;
      inspector.open(step.turn);
      return;
    }
    window.history.pushState({ paneDepth: depth + 1 }, "");
    steps.splice(depth + 1, Infinity, step);
    render(depth + 1);
  }

  function back(all = false) {
    if (depth) window.history.go(all ? -depth : -1);
  }

  window.addEventListener("popstate", ({ state }) => {
    if (state?.settingsDepth) return;
    const next = state?.paneDepth ?? 0;
    if (next !== depth && steps[next]) render(next);
  });

  function reset({ keepFiles = false } = {}) {
    const remaining = keepFiles && files.panel.open ? 1 : 0;
    if (depth > remaining) {
      const rewind = () => {
        const current = window.history.state?.paneDepth;
        if (current > remaining) window.history.go(remaining - current);
      };
      // New can be selected while Settings is still navigating back to the chat.
      if (window.history.state?.settingsDepth) window.addEventListener("popstate", rewind, { once: true });
      else rewind();
    }
    depth = remaining;
    steps.length = 1;
    if (remaining) steps.push({ files: true });
    else files.reset();
    inspector?.close();
  }

  return { files, inspector, back, reset };
}
