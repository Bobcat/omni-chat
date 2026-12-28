import { downloadFile, listFiles } from "../../api-client.js";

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
  const groups = panel.querySelector(".file-groups");
  const template = panel.querySelector("template").content.firstElementChild;
  const switchToFiles = root.querySelector("#inspector .switch-pane");
  const dismiss = panel.querySelector(".pane-close");
  const downloads = new Map();
  let pending;

  async function save(row, tree, path, key) {
    const id = chatId();
    const size = row.querySelector("small");
    downloads.set(key, row);
    row.disabled = true;
    size.textContent = "Downloading…";
    if (!pending) status.textContent = "";
    try {
      saveBlob(await downloadFile(id, tree, path), path.split("/").at(-1));
    } catch (error) {
      if (id !== chatId() || !panel.open) return;
      if (error.status === 404) refresh("That file is no longer available.");
      else status.textContent = "Could not download this file. Try again.";
    } finally {
      downloads.delete(key);
      row.disabled = false;
      size.textContent = row.dataset.size;
    }
  }

  async function refresh(notice = "") {
    if (!panel.open || root.hidden) return;
    pending?.abort();
    pending = new AbortController();
    const { signal } = pending;
    status.textContent = "Loading files…";
    try {
      const files = await listFiles(chatId(), signal);
      if (signal.aborted) return;
      groups.replaceChildren();
      for (const [tree, title] of [["input", "Uploads"], ["output", "Generated files"]]) {
        if (!files[tree].length) continue;
        const heading = document.createElement("h3");
        heading.textContent = title;
        groups.append(heading);
        for (const { path, size } of files[tree]) {
          const key = `${chatId()}/${tree}/${path}`;
          const row = downloads.get(key) ?? template.cloneNode(true);
          row.querySelector("bdi").textContent = path;
          const unit = size >= 1048576 ? 2 : size >= 1024 ? 1 : 0;
          row.dataset.size = (size / 1024 ** unit).toLocaleString(undefined,
            { maximumFractionDigits: 1 }) + [" B", " KiB", " MiB"][unit];
          if (!row.disabled) row.querySelector("small").textContent = row.dataset.size;
          row.title = `/${tree}/${path} · ${size.toLocaleString()} B`;
          row.setAttribute("aria-label", `Download /${tree}/${path}`);
          row.onclick = () => save(row, tree, path, key);
          groups.append(row);
        }
      }
      status.textContent = notice || (groups.childElementCount ? "" : "No files in this chat yet.");
    } catch (error) {
      if (signal.aborted) return;
      if (error.status === 403 || error.status === 404) groups.replaceChildren();
      status.textContent = "Could not load files. Reopen Files to try again.";
    } finally {
      if (!signal.aborted) pending = null;
    }
  }

  function close() {
    pending?.abort();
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
  panel.oncancel = dismiss.onclick = () => {
    const inspecting = root.querySelector("#inspector").open;
    if (inspecting && panel.matches(":modal")) return backToInspector();
    close();
    if (inspecting) inspector.close(true);
    else button.focus();
  };
  window.addEventListener("focus", () => refresh());
  return { button, panel, close, reset, refresh };
}
