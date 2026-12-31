import { mountFiles } from "./files.js";
import { mountInspector } from "./inspector.js";

export function mountPanes(root, { dev, chatId, display, copyButton, showPane }) {
  // Only the depth goes into browser history. The current chat owns the selections.
  const steps = [{}];
  let depth = 0;
  let navigating = false;
  let pendingStep;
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
    if (navigating) return;
    // Replace even a Preview revisited via Forward with the new pane.
    if (window.history.state?.htmlPreview) {
      pendingStep = step;
      go(0);
      return;
    }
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
    const distance = delta - (window.history.state?.htmlPreview ?? 0);
    if (!distance || navigating) return;
    const returning = files.stopPreview();
    if (returning) {
      returning.then(() => go(delta));
      return;
    }
    navigating = true;
    window.history.go(distance);
  }

  function back(all = false) {
    if (depth) go(all ? -depth : -1);
  }

  function sync({ dropPreview = false } = {}) {
    const { state } = window.history;
    if (state?.settingsDepth) return;
    const next = state?.paneDepth ?? 0;
    // Deleting a turn can keep Files open at the same depth after Preview stops.
    if (!steps[next] || (dropPreview && state?.htmlPreview)) go(depth - next);
    else if (next !== depth) render(next);
  }

  window.addEventListener("popstate", () => {
    navigating = false;
    const step = pendingStep;
    pendingStep = null;
    sync();
    if (step && files.panel.open && !window.history.state?.htmlPreview) visit(step);
  });
  sync();

  function reset({ keepFiles = false } = {}) {
    pendingStep = null;
    files.stopPreview();
    depth = keepFiles && files.panel.open ? 1 : 0;
    steps.length = 1;
    if (depth) steps.push({ files: true });
    else files.reset();
    inspector?.close();
    sync({ dropPreview: true });
  }

  return { files, inspector, back, reset };
}
