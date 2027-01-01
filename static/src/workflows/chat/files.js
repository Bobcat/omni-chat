import { createFileViewer } from "../../../foundation/file-viewer/index.js";
import { downloadFile, listFiles } from "../../api-client.js";
import { renderDocumentMarkdown } from "./markdown.js";

export function saveBlob(blob, name) {
  const link = document.createElement("a");
  link.download = name;
  link.href = URL.createObjectURL(blob);
  link.click();
  setTimeout(() => URL.revokeObjectURL(link.href), 0);
}

export function mountFiles(root, chatId, { showPane, onOpen, onFile, back: navigateBack, unavailable }) {
  const button = root.querySelector("#files-toggle");
  const panel = root.querySelector("#chat-files");
  const status = panel.querySelector("[role=status]");
  const downloadError = panel.querySelector("[role=alert]");
  const groups = panel.querySelector(".file-groups");
  const template = panel.querySelector("template").content.firstElementChild;
  const switchToFiles = root.querySelector("#inspector .switch-pane");
  const dismiss = panel.querySelector(".pane-close");
  const title = panel.querySelector("h2");
  const back = panel.querySelector(".file-back");
  const download = panel.querySelector(".file-save");
  const preview = panel.querySelector(".file-preview");
  const viewer = createFileViewer(preview, {
    renderMarkdown: renderDocumentMarkdown, htmlPreviewOrigin: document.body.dataset.preview,
  });
  const removed = "This file was removed. You can still download this copy.";
  const downloads = new Map();
  let pending;
  let returnPosition;
  let current;

  function startRequest() {
    pending?.abort();
    pending = new AbortController();
    return pending.signal;
  }

  function clearPreview() {
    pending?.abort();
    pending = null;
    current = null;
    returnPosition = null;
    viewer.clear();
    download.onclick = null;
    preview.hidden = back.hidden = download.hidden = true;
    title.textContent = "Files";
    groups.hidden = false;
    status.textContent = "";
  }

  function offerReload(text, label) {
    status.textContent = text + " ";
    const action = document.createElement("button");
    action.type = "button";
    action.textContent = label;
    action.onclick = current.reload;
    status.append(action);
  }

  function changed(change) {
    const state = current && change?.paths[current.path];
    if (!state || change.at <= current.seen) return;
    if (pending) {
      if (!current.queued || change.at > current.queued.at) current.queued = change;
      return;
    }
    if (download.hidden) return;
    current.seen = change.at;
    if (state === "removed") status.textContent = removed;
    else offerReload("A newer version is available.", "Reload");
  }

  async function showFile(tree, path) {
    const signal = startRequest();
    current ??= { path: `${tree}/${path}`, reload: () => showFile(tree, path) };
    const name = path.split("/").at(-1);
    title.textContent = name;
    const directory = document.createElement("small");
    directory.textContent = `/${tree}/${path.slice(0, -name.length)}`;
    title.append(directory);
    groups.hidden = true;
    preview.hidden = back.hidden = false;
    back.focus();
    status.textContent = "Loading file…";
    try {
      const { blob, opened } = await downloadFile(chatId(), tree, path, signal);
      if (signal.aborted) return;
      current.seen = opened;
      status.textContent = "";
      download.onclick = () => {
        downloadError.textContent = "";
        saveBlob(blob, name);
      };
      viewer.open(name, blob, { keepPosition: !download.hidden });
      download.hidden = false;
    } catch (error) {
      if (signal.aborted) return;
      if (error.status === 404 && download.hidden) return unavailable("That file is no longer available.");
      if (error.status === 404) status.textContent = removed;
      else offerReload("Could not open this file.", "Retry");
    } finally {
      if (!signal.aborted) {
        pending = null;
        changed(current.queued);
        current.queued = null;
      }
    }
  }

  async function save(row, tree, path, key) {
    const id = chatId();
    const size = row.querySelector("small");
    downloads.set(key, row);
    row.disabled = true;
    size.textContent = "Downloading…";
    downloadError.textContent = "";
    try {
      saveBlob((await downloadFile(id, tree, path)).blob, path.split("/").at(-1));
    } catch (error) {
      if (id !== chatId() || !panel.open) return;
      const missing = error.status === 404;
      downloadError.textContent = missing ? `/${tree}/${path} is no longer available.`
        : `Could not download /${tree}/${path}. Try again.`;
      if (missing) refresh();
    } finally {
      downloads.delete(key);
      row.disabled = false;
      size.textContent = row.dataset.size;
    }
  }

  async function refresh(notice = "") {
    if (!panel.open || root.hidden || groups.hidden) return;
    const signal = startRequest();
    status.textContent = "Loading files…";
    try {
      const files = await listFiles(chatId(), signal);
      if (signal.aborted) return;
      const active = document.activeElement;
      const position = returnPosition;
      const restore = position && active === dismiss && groups.scrollTop === position.initialTop;
      const focus = groups.contains(active) ? active.ariaLabel : null;
      const top = restore ? position.top : groups.scrollTop;
      let target;
      groups.replaceChildren();
      for (const [tree, label] of [["input", "Uploads"], ["output", "Generated files"]]) {
        if (!files[tree].length) continue;
        const heading = document.createElement("h3");
        heading.textContent = label;
        groups.append(heading);
        for (const { path, size } of files[tree]) {
          const key = `${chatId()}/${tree}/${path}`;
          const row = downloads.get(key)?.parentElement ?? template.cloneNode(true);
          const [view, saveButton] = row.children;
          row.querySelector("bdi").textContent = path;
          const unit = size >= 1048576 ? 2 : size >= 1024 ? 1 : 0;
          saveButton.dataset.size = (size / 1024 ** unit).toLocaleString(undefined,
            { maximumFractionDigits: 1 }) + [" B", " KiB", " MiB"][unit];
          if (!saveButton.disabled) saveButton.querySelector("small").textContent = saveButton.dataset.size;
          view.title = saveButton.title = `/${tree}/${path} · ${size.toLocaleString()} B`;
          view.ariaLabel = `Open /${tree}/${path}`;
          saveButton.ariaLabel = `Download /${tree}/${path}`;
          view.onclick = () => onFile({ tree, path, key, top: groups.scrollTop });
          saveButton.onclick = () => save(saveButton, tree, path, key);
          if ((restore && position.key === key) || focus === view.ariaLabel) target = view;
          if (focus === saveButton.ariaLabel) target = saveButton;
          groups.append(row);
        }
      }
      status.textContent = notice || (groups.childElementCount ? "" : "No files in this chat yet.");
      groups.scrollTop = top;
      target?.focus({ preventScroll: true });
    } catch (error) {
      if (signal.aborted) return;
      if (error.status === 403 || error.status === 404) groups.replaceChildren();
      status.textContent = "Could not load files. Reopen Files to try again.";
    } finally {
      if (!signal.aborted) {
        returnPosition = null;
        pending = null;
      }
    }
  }

  function close(restoreFocus = false) {
    clearPreview();
    downloadError.textContent = "";
    panel.close();
    if (restoreFocus) (root.querySelector("#inspector:modal") ? switchToFiles : button).focus({ preventScroll: true });
  }

  function reset() {
    close();
    groups.replaceChildren();
  }

  function open(file, position, notice) {
    if (!panel.open) showPane(panel);
    clearPreview();
    if (file) return showFile(file.tree, file.path);
    dismiss.focus({ preventScroll: true });
    if (position) returnPosition = { ...position, initialTop: groups.scrollTop };
    refresh(notice);
  }

  button.onclick = switchToFiles.onclick = onOpen;
  back.onclick = () => navigateBack();
  panel.querySelector(".switch-pane").onclick = () => navigateBack();
  panel.oncancel = dismiss.onclick = event => {
    if (event.type === "cancel" && !preview.hidden) {
      if (event.cancelable) event.preventDefault();
      else {
        // Browsers limit how often a modal dialog can refuse a close request.
        panel.close();
        showPane(panel);
      }
      return back.click();
    }
    event.preventDefault();
    navigateBack(!panel.matches(":modal"));
  };
  window.addEventListener("focus", () => refresh());
  return { button, panel, open, close, reset, refresh, changed, stopPreview: viewer.stopPreview };
}
