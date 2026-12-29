import { pickFiles } from "../../../foundation/spa-foundation/index.js";
import { uploadFile } from "../../api-client.js";

export function uploadPicker(form, { mobile, changed, notice }) {
  const add = form.querySelector("#add-files");
  const list = form.querySelector("#uploads");
  let items = [];

  add.addEventListener("click", async () => {
    const draft = items;
    let files;
    try {
      files = await pickFiles({ multiple: true, preferFileSystem: mobile.matches });
    } catch {
      if (items === draft) notice("Couldn’t open the selected files. Try again.", true);
      return;
    }
    if (items !== draft || add.hidden || add.disabled || !files.length) return;
    append(files);
    notice("");
    changed();
  });

  function append(files, saved = false) {
    for (const file of files) {
      const row = document.createElement("li");
      const name = document.createElement("bdi");
      name.textContent = file.name;
      name.title = file.name;
      const remove = document.createElement("button");
      remove.type = "button";
      remove.textContent = "×";
      remove.setAttribute("aria-label", `Remove ${file.name} from this message`);
      const item = { file, row, remove };
      if (saved) markSaved(item, file.name);
      remove.addEventListener("click", () => {
        items.splice(items.indexOf(item), 1);
        row.remove();
        changed();
      });
      row.append(name, remove);
      list.append(row);
      items.push(item);
    }
  }

  function markSaved(item, name) {
    item.saved = name;
    item.row.dataset.saved = "";
    item.row.title = "Uploaded to this chat";
  }

  return {
    get selected() { return items.length > 0; },
    restore(names) { append(names.map(name => ({ name })), true); },
    update(hidden, disabled) {
      add.hidden = hidden || document.body.dataset.files !== "1";
      add.disabled = disabled;
      for (const item of items) item.remove.disabled = disabled;
    },
    clear() {
      items = [];
      list.replaceChildren();
    },
    async send(target, signal, onChange) {
      const names = new Set();
      for (const item of items) {
        signal.throwIfAborted();
        if (!item.saved) {
          try {
            markSaved(item, (await uploadFile(target, item.file, signal)).name);
          } catch (error) {
            signal.throwIfAborted();
            if (error.status !== 409) throw error;
            if (!window.confirm(`Replace “${item.file.name}” in this chat?`)) {
              throw new Error("The existing file was kept. Remove the file from this message or try again.");
            }
            const result = await uploadFile(target, item.file, signal, true);
            signal.throwIfAborted();
            markSaved(item, result.name);
            onChange(result.file_changes);
          }
        }
        names.add(item.saved);
      }
      return [...names];
    },
  };
}
