import { getChatSettings, saveChatSettings } from "../../api-client.js";

const key = "omni-chat.new-chats";

export function mountChatSettings(onDone) {
  const defaults = document.querySelector("#new-chats-options form");
  const dialog = document.querySelector("#chat-settings");
  const saved = defaults.cloneNode(true);
  dialog.querySelector(".dialog-body").append(saved);
  let serverDefaults;
  let editing;

  function preference() {
    try {
      const pair = JSON.parse(localStorage.getItem(key));
      if (typeof pair?.transcript_access === "boolean" &&
          [...defaults.elements.mode].some((radio) => radio.value === pair.tool_history_mode)) {
        return { tool_history_mode: pair.tool_history_mode, transcript_access: pair.transcript_access };
      }
    } catch {
      // Browser storage may be disabled.
    }
  }

  function display(form, pair, status = "") {
    form.elements.mode.value = pair?.tool_history_mode ?? "";
    form.elements.access.checked = pair?.transcript_access ?? false;
    form.querySelector("fieldset").hidden = !pair;
    form.elements.access.closest("label").hidden = !pair;
    form.querySelector("[type=submit]").disabled = !pair;
    form.querySelector("[role=status]").textContent = status;
  }

  function reset() {
    display(defaults, preference() ?? serverDefaults, serverDefaults ? "" : "Waiting for chat settings…");
  }

  function configure({ chat_defaults, transcript_blocked: blocked }) {
    const initial = !serverDefaults;
    serverDefaults = chat_defaults;
    for (const form of [defaults, saved]) {
      form.elements.access.disabled = Boolean(blocked);
      form.querySelector(".restriction").textContent = blocked ? "Unavailable · " + blocked : "";
    }
    if (initial) reset();
  }

  async function edit(id, title) {
    const request = new AbortController();
    editing = id;
    dialog.querySelector("strong").textContent = title;
    display(saved, null, "Loading…");
    dialog.showModal();
    dialog.addEventListener("close", () => request.abort(), { once: true });
    try {
      const pair = await getChatSettings(id, request.signal);
      if (request.signal.aborted) return;
      display(saved, pair);
      saved.querySelector(":checked").focus();
    } catch (error) {
      if (!request.signal.aborted) display(saved, null, error.message);
    }
  }

  for (const form of [defaults, saved]) {
    for (const input of form.querySelectorAll("input")) {
      const label = input.closest("label");
      input.setAttribute("aria-label", label.querySelector("span").firstChild.textContent);
      const descriptions = [...label.querySelectorAll("small")].map((small, index) =>
        small.id = `${form === saved ? "chat" : "new"}-${input.value}-${index}`);
      input.setAttribute("aria-describedby", descriptions.join(" "));
    }
    const status = form.querySelector("[role=status]");
    form.addEventListener("change", () => { status.textContent = ""; });
    form.querySelector("[type=button]").onclick = () => {
      if (form === saved) return dialog.close();
      reset();
      onDone();
    };
    form.onsubmit = async (event) => {
      event.preventDefault();
      const pair = { tool_history_mode: form.elements.mode.value, transcript_access: form.elements.access.checked };
      if (form === defaults) {
        try {
          localStorage.setItem(key, JSON.stringify(pair));
          status.textContent = "Saved";
          onDone();
        } catch {
          status.textContent = "Could not save settings in this browser.";
        }
        return;
      }
      form.inert = true;
      status.textContent = "Saving…";
      try {
        await saveChatSettings(editing, pair);
        dialog.close();
      } catch (error) {
        status.textContent = error.message;
      } finally {
        form.inert = false;
      }
    };
  }
  dialog.oncancel = (event) => { if (saved.inert) event.preventDefault(); };
  return { configure, preference, reset, edit };
}
