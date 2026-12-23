import { uploadFile } from "../../api-client.js";

export function uploadPicker(form, changed) {
  const add = form.querySelector("#add-files");
  const picker = form.querySelector("#upload-picker");
  const list = form.querySelector("#uploads");
  let items = [];

  add.addEventListener("click", () => picker.click());
  picker.addEventListener("change", () => {
    if (add.hidden || add.disabled) return;
    for (const file of picker.files) {
      const row = document.createElement("li");
      const name = document.createElement("bdi");
      name.textContent = file.name;
      name.title = file.name;
      const remove = document.createElement("button");
      remove.type = "button";
      remove.textContent = "×";
      remove.setAttribute("aria-label", `Remove ${file.name} from this message`);
      const item = { file, row, remove };
      remove.addEventListener("click", () => {
        items.splice(items.indexOf(item), 1);
        row.remove();
        changed();
      });
      row.append(name, remove);
      list.append(row);
      items.push(item);
    }
    picker.value = "";
    changed();
  });

  return {
    get selected() { return items.length > 0; },
    update(hidden, disabled) {
      add.hidden = hidden || document.body.dataset.files !== "1";
      add.disabled = disabled;
      for (const item of items) item.remove.disabled = disabled;
    },
    clear() {
      items = [];
      picker.value = "";
      list.replaceChildren();
    },
    async send(target, signal) {
      const names = new Set();
      for (const item of items) {
        signal.throwIfAborted();
        if (!item.saved) {
          try {
            item.saved = await uploadFile(target, item.file, signal);
          } catch (error) {
            signal.throwIfAborted();
            if (error.status !== 409) throw error;
            if (!window.confirm(`Replace “${item.file.name}” in this chat?`)) {
              throw new Error("The existing file was kept. Remove the file from this message or try again.");
            }
            item.saved = await uploadFile(target, item.file, signal, true);
          }
          item.row.dataset.saved = "";
          item.row.title = "Uploaded to this chat";
        }
        names.add(item.saved);
      }
      return [...names];
    },
  };
}
