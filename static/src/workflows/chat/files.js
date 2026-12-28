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

export function mountFiles(root, chatId, inspector, showPane) {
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
  const viewer = createFileViewer(preview, { renderMarkdown: renderDocumentMarkdown });
  const downloads = new Map();
  let pending;
  let returnPosition;

  function startRequest() {
    pending?.abort();
    pending = new AbortController();
    return pending.signal;
  }

  function clearPreview() {
    pending?.abort();
    pending = null;
    returnPosition = null;
    viewer.clear();
    download.onclick = back.onclick = null;
    preview.hidden = back.hidden = download.hidden = true;
    title.textContent = "Files";
    groups.hidden = false;
    status.textContent = "";
  }

  async function showFile(tree, path, position) {
    const signal = startRequest();
    const name = path.split("/").at(-1);
    title.textContent = name;
    const directory = document.createElement("small");
    directory.textContent = `/${tree}/${path.slice(0, -name.length)}`;
    title.append(directory);
    groups.hidden = true;
    preview.hidden = back.hidden = false;
    function returnToList(notice) {
      clearPreview();
      dismiss.focus({ preventScroll: true });
      returnPosition = { ...position, initialTop: groups.scrollTop };
      refresh(notice);
    }
    back.onclick = () => returnToList();
    back.focus();
    status.textContent = "Loading file…";
    try {
      const blob = await downloadFile(chatId(), tree, path, signal);
      if (signal.aborted) return;
      status.textContent = "";
      download.onclick = () => {
        downloadError.textContent = "";
        saveBlob(blob, name);
      };
      download.hidden = false;
      viewer.open(name, blob);
    } catch (error) {
      if (signal.aborted) return;
      if (error.status === 404) return returnToList("That file is no longer available.");
      status.textContent = "Could not open this file. ";
      const retry = document.createElement("button");
      retry.textContent = "Retry";
      retry.onclick = () => showFile(tree, path, position);
      status.append(retry);
    } finally {
      if (!signal.aborted) pending = null;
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
      saveBlob(await downloadFile(id, tree, path), path.split("/").at(-1));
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
          view.onclick = () => showFile(tree, path, { key, top: groups.scrollTop });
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

  function close() {
    clearPreview();
    downloadError.textContent = "";
    panel.close();
  }

  function reset() {
    close();
    groups.replaceChildren();
  }

  function open() {
    showPane(panel);
    dismiss.focus();
    refresh();
  }

  button.onclick = switchToFiles.onclick = open;
  function backToInspector() {
    close();
    (root.hasAttribute("data-wide") ? button : switchToFiles).focus();
  }

  panel.querySelector(".switch-pane").onclick = backToInspector;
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
    const inspecting = root.querySelector("#inspector").open;
    if (inspecting && panel.matches(":modal")) return backToInspector();
    close();
    if (inspecting) inspector.close(true);
    else button.focus();
  };
  window.addEventListener("focus", () => refresh());
  return { button, panel, close, reset, refresh };
}
