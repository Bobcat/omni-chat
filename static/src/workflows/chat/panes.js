import { mountFiles } from "./files.js";
import { mountInspector } from "./inspector.js";

export function mountPanes(root, { dev, chatId, display, copyButton, showPane }) {
  // Only the depth goes into browser history. The current chat owns the selections.
  const steps = [{}];
  let depth = 0;
  let navigating = false;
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

  function go(delta) {
    if (!delta || navigating) return;
    const returning = files.stopPreview();
    if (returning) {
      returning.then(() => go(delta));
      return;
    }
    navigating = true;
    // Forward can revisit an inactive Preview entry. Close still leaves Files in one action.
    window.history.go(delta - (window.history.state?.htmlPreview ?? 0));
  }

  function back(all = false) {
    if (depth) go(all ? -depth : -1);
  }

  function sync() {
    const { state } = window.history;
    if (state?.settingsDepth) return;
    const next = state?.paneDepth ?? 0;
    // A reload or chat switch leaves browser entries without a matching panel.
    if (!steps[next]) go(depth - next);
    else if (next !== depth) render(next);
  }

  window.addEventListener("popstate", () => {
    navigating = false;
    sync();
  });
  sync();

  function reset({ keepFiles = false } = {}) {
    depth = keepFiles && files.panel.open ? 1 : 0;
    steps.length = 1;
    if (depth) steps.push({ files: true });
    else files.reset();
    inspector?.close();
    sync();
  }

  return { files, inspector, back, reset };
}
