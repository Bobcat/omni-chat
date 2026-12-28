import { getChatSettings, saveChatSettings } from "../../api-client.js";

const key = "omni-chat.new-chats";

export function mountChatSettings() {
  const defaults = document.querySelector("#new-chats-options form");
  const dialog = document.querySelector("#chat-settings");
  const saved = dialog.querySelector("form");
  const body = dialog.querySelector(".dialog-body");
  body.append(...defaults.cloneNode(true).children);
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
    if (form === saved) form.querySelector("[type=submit]").disabled = !pair;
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
      if (body.scrollHeight <= body.clientHeight) saved.querySelector(":checked").focus();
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
  }

  function values(form) {
    return { tool_history_mode: form.elements.mode.value, transcript_access: form.elements.access.checked };
  }

  defaults.onchange = () => {
    const status = defaults.querySelector("[role=status]");
    try {
      localStorage.setItem(key, JSON.stringify(values(defaults)));
      status.textContent = "";
    } catch {
      reset();
      status.textContent = "Could not save settings in this browser.";
      status.scrollIntoView({ block: "nearest" });
    }
  };
  window.addEventListener("storage", event => {
    if (event.key === key || event.key === null) reset();
  });

  const status = saved.querySelector("[role=status]");
  saved.onchange = () => { status.textContent = ""; };
  saved.querySelector("[type=button]").onclick = () => dialog.close();
  saved.onsubmit = async event => {
    event.preventDefault();
    saved.inert = true;
    status.textContent = "Saving…";
    try {
      await saveChatSettings(editing, values(saved));
      dialog.close();
    } catch (error) {
      status.textContent = error.message;
      status.scrollIntoView({ block: "nearest" });
    } finally {
      saved.inert = false;
    }
  };
  dialog.oncancel = (event) => { if (saved.inert) event.preventDefault(); };
  return { configure, preference, reset, edit };
}
