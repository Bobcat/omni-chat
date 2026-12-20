import { downloadTemporary, endTemporary, startTemporary, temporaryStatus } from "../../api-client.js";

export function temporaryChat(root, { changed, notice }) {
  const button = root.querySelector("#temporary-toggle");
  const welcome = root.querySelector("#temporary-welcome");
  const dialog = root.querySelector("#temporary-dialog");
  const choices = dialog.querySelector(".temporary-choices");
  const cancel = dialog.querySelector('[value="cancel"]');
  const confirm = dialog.querySelector('[value="confirm"]');
  const publicChat = document.body.dataset.publicChat === "1";
  const cloudflareNotice = "Cloudflare can read messages and replies on this site. " +
    "OmniChat can’t guarantee how long Cloudflare keeps them.";
  let session = null;
  let timer;
  let pending = false;
  let version = 0;
  let transfers = new AbortController();

  function ask(title, text, action, sessions = []) {
    dialog.querySelector("h2").textContent = title;
    dialog.querySelector("p").textContent = text;
    choices.replaceChildren();
    for (const [index, item] of sessions.entries()) {
      const row = document.createElement("label");
      const radio = document.createElement("input");
      radio.type = "radio";
      radio.name = "replace-chat";
      radio.value = String(index);
      radio.addEventListener("change", () => { confirm.disabled = false; });
      const time = (value) => new Date(value * 1000).toLocaleTimeString();
      row.append(radio, "Started " + time(item.started) + " · Last used " + time(item.last));
      choices.append(row);
    }
    cancel.textContent = action ? "Cancel" : "Close";
    confirm.hidden = !action;
    confirm.disabled = sessions.length > 0;
    confirm.textContent = action;
    dialog.returnValue = "cancel";
    dialog.showModal();
    cancel.focus({ preventScroll: true });
    return new Promise((resolve) => dialog.addEventListener("close", () => {
      const index = choices.querySelector("input:checked")?.value;
      resolve(dialog.returnValue === "confirm" ? sessions[index]?.replacement ?? true : false);
      choices.replaceChildren();
    }, { once: true }));
  }

  welcome.querySelector("button").addEventListener("click", () => {
    const minutes = session.idle_s / 60;
    void ask("About Temporary Chat", "Closing or reloading this tab ends access. " +
      "The session expires after " + minutes + " minutes of inactivity. " +
      (publicChat ? cloudflareNotice + " " : "Saved downloads stay on your device. ") +
      "OmniChat uses a local model. Web search sends queries to DeepSeek Search, " +
      "which has its own retention policy. Technical records such as request times may remain.", "");
  });

  function warnBeforeLeaving(event) {
    event.preventDefault();
    event.returnValue = true;
  }

  function clear() {
    window.removeEventListener("beforeunload", warnBeforeLeaving);
    version++;
    clearTimeout(timer);
    transfers.abort();
    transfers = new AbortController();
    session = null;
    pending = false;
    if (dialog.open) dialog.close("cancel");
    document.body.classList.remove("temporary-chat");
    welcome.hidden = true;
  }

  function expire(current) {
    if (current !== session) return;
    clear();
    changed("ended");
  }

  async function check(current) {
    if (!current || current !== session) return;
    clearTimeout(timer);
    try {
      const result = await temporaryStatus(current);
      if (current !== session) return;
      clearTimeout(timer);
      timer = setTimeout(() => check(current), Math.max(1000, result.idle_s * 1000));
    } catch (error) {
      if (current !== session) return;
      clearTimeout(timer);
      if (error.status === 404) expire(current);
      else timer = setTimeout(() => check(current), 5000);
    }
  }

  async function start() {
    if (pending || session) return;
    const generation = ++version;
    pending = true;
    changed("pending");
    try {
      if (publicChat) {
        const accepted = await ask("Start Temporary Chat?",
          "This chat won’t appear in your history. " + cloudflareNotice, "Start chat");
        if (!accepted || generation !== version) return;
      }
      let result = await startTemporary();
      if (generation === version && result.choices?.length) {
        const replacement = await ask("Replace a temporary chat?",
          result.error + " Choose an idle session to end. Its messages and downloads will be lost.",
          "Replace chat", result.choices);
        if (!replacement || generation !== version) return;
        result = await startTemporary(replacement);
      }
      if (generation !== version) {
        if (result.key) void endTemporary(result).catch(() => {});
        return;
      }
      if (!result.key) throw new Error(result.error);
      session = result;
      document.body.classList.add("temporary-chat");
      timer = setTimeout(() => check(result), result.idle_s * 1000);
      changed("started");
    } catch (error) {
      if (generation === version) notice(error.message, true);
    } finally {
      if (generation === version) {
        pending = false;
        changed("ready");
      }
    }
  }

  async function leave(hasContent) {
    if (pending || dialog.open) return false;
    const current = session;
    if (!current) return true;
    if (hasContent && !await ask("End Temporary Chat?",
      "Your messages and files will no longer be accessible. Download any files you want to keep before leaving.",
      "End chat")) return false;
    if (session !== current) return false;
    pending = true;
    changed("pending");
    try {
      await endTemporary(current);
    } catch (error) {
      if (error.status !== 404) {
        pending = false;
        changed("ready");
        notice("Couldn’t confirm the end of this chat. Try again.", true);
        return false;
      }
    }
    if (session !== current) return false;
    clear();
    return true;
  }

  async function download(file) {
    const current = session;
    if (!current) return;
    try {
      const blob = await downloadTemporary(current, file, transfers.signal);
      if (current !== session) return;
      const link = document.createElement("a");
      link.download = file.name;
      link.href = URL.createObjectURL(blob);
      link.click();
      setTimeout(() => URL.revokeObjectURL(link.href), 0);
    } catch (error) {
      if (current !== session) return;
      notice("This file is unavailable.", true);
      if (error.status === 404) await check(current);
    }
  }

  window.addEventListener("focus", () => void check(session));
  window.addEventListener("pagehide", () => {
    if (pending || session) {
      if (session) void endTemporary(session).catch(() => {});
      clear();
      changed("departed");
    }
  });

  return {
    button, start, leave, download, check, expire,
    get session() { return session; },
    get pending() { return pending; },
    render(available, started, hasMessages, hasContent) {
      if (session && hasContent) window.addEventListener("beforeunload", warnBeforeLeaving);
      else window.removeEventListener("beforeunload", warnBeforeLeaving);
      button.hidden = !session && (!available || started);
      button.disabled = pending;
      button.setAttribute("aria-pressed", String(Boolean(session)));
      button.title = session ? "End Temporary Chat" : "Start Temporary Chat";
      button.setAttribute("aria-label", button.title);
      welcome.hidden = !session || hasMessages;
    },
  };
}
