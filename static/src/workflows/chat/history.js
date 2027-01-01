import { deleteConversation, getConversation, listConversations, renameConversation } from "../../api-client.js";

export function mountChatHistory(root, { selectChat, openChat, editSettings }) {
  const list = root.querySelector("ul");
  const status = root.querySelector("p");
  const dialog = document.querySelector("#delete-dialog");
  const options = document.querySelector("#chat-options");
  const settings = options.firstElementChild;
  if (!editSettings) settings.remove();
  options.firstElementChild.autofocus = true;
  let chats = [];
  let activeId = null;
  let refreshVersion = 0;
  let opening = null;
  let press = null;

  function cancelPress() {
    clearTimeout(press?.timer);
    press = null;
  }

  function showOptions(button) {
    button.focus({ preventScroll: true });
    button.click();
  }

  list.addEventListener("touchstart", ({ target, touches }) => {
    cancelPress();
    const more = target.closest("li")?.querySelector(".chat-history-options");
    if (touches.length !== 1 || !more?.offsetWidth) return;
    press = {};
    press.timer = setTimeout(() => {
      if (!more.offsetWidth) return;
      press.opened = more;
      showOptions(more);
    }, 500);
  }, { passive: true });
  list.addEventListener("pointercancel", cancelPress);
  list.addEventListener("touchend", (event) => {
    if (press?.opened) {
      event.preventDefault();
      // WebKit can dismiss the menu on pointerup before touchend.
      if (!options.matches(":popover-open")) showOptions(press.opened);
    }
    cancelPress();
  });
  list.addEventListener("contextmenu", (event) => {
    if (press || event.pointerType === "touch") event.preventDefault();
  });

  function cancelOpen() {
    opening?.abort();
    opening = null;
  }

  async function open(id, revisit = false) {
    cancelOpen();
    const request = new AbortController();
    opening = request;
    status.textContent = "";
    try {
      if (!revisit) await selectChat();
      if (opening !== request) return;
      if (activeId === id && id !== null) return true;
      const step = window.history.state?.chatStep;
      const chat = id === null ? null : await getConversation(id, request.signal);
      if (revisit && step !== window.history.state?.chatStep) return;
      if (opening === request) return await openChat(chat, revisit);
    } catch (error) {
      if (request.signal.aborted) return;
      if (revisit && error.status === 404) return "removed";
      status.textContent = error.message;
      return false;
    } finally {
      if (opening === request) opening = null;
    }
  }

  function rename(chat) {
    const editor = document.querySelector("#rename-chat");
    const form = editor.querySelector("form");
    const input = form.querySelector("input");
    const error = form.querySelector("[role=alert]");
    input.value = chat.title || "";
    error.textContent = "";
    form.querySelector("[type=button]").onclick = () => editor.close();
    editor.oncancel = event => { if (form.inert) event.preventDefault(); };
    form.onsubmit = async event => {
      event.preventDefault();
      form.inert = true;
      try {
        const title = input.value.trim();
        await renameConversation(chat.id, title);
        chats = chats.map(row => row.id === chat.id ? { ...row, title } : row);
        editor.close();
        refresh();
      } catch (failure) {
        error.textContent = failure.message;
      } finally {
        form.inert = false;
      }
    };
    editor.showModal();
    input.select();
  }

  async function remove(chat) {
    dialog.returnValue = "cancel";
    dialog.showModal();
    await new Promise((resolve) => dialog.addEventListener("close", resolve, { once: true }));
    if (dialog.returnValue !== "delete") return;
    cancelOpen();
    status.textContent = "";
    try {
      await deleteConversation(chat.id);
      chats = chats.filter(row => row.id !== chat.id);
      if (activeId === chat.id) await openChat(null);
      else await refresh();
    } catch (error) {
      status.textContent = error.message;
    }
  }

  function render() {
    cancelPress();
    options.hidePopover();
    const focused = document.activeElement?.dataset.optionsFor;
    list.replaceChildren();
    for (const chat of chats) {
      const title = chat.title || "New chat";
      const row = document.createElement("li");
      row.classList.toggle("active", activeId === chat.id);

      const select = document.createElement("button");
      select.type = "button";
      select.className = "chat-history-open";
      select.textContent = title;
      select.title = title;
      if (chat.updated_at) select.dataset.updatedAt = chat.updated_at;
      if (activeId === chat.id) select.setAttribute("aria-current", "true");
      select.addEventListener("click", () => open(chat.id));

      const more = document.createElement("button");
      more.type = "button";
      more.className = "chat-history-options";
      more.dataset.optionsFor = chat.id;
      more.setAttribute("aria-label", "Options for " + title);
      more.popoverTargetElement = options;
      more.addEventListener("click", () => {
        options.onclick = (event) => {
          if (event.target.tagName !== "BUTTON") return;
          options.hidePopover();
          more.focus();
          if (event.target === settings) editSettings(chat.id, title);
          else if (event.target.value === "rename") rename(chat);
          else if (event.target.value === "delete") remove(chat);
        };
      });
      row.append(select, more);
      list.append(row);
      if (focused === chat.id) more.focus({ preventScroll: true });
    }
  }

  async function refresh(id = activeId) {
    const version = ++refreshVersion;
    activeId = id;
    render();
    try {
      const entries = await listConversations();
      if (version !== refreshVersion) return;
      chats = entries;
      render();
      status.textContent = entries.length ? "" : "No saved chats yet.";
      return true;
    } catch (error) {
      if (version === refreshVersion) status.textContent = error.message;
    }
  }

  return { refresh, open };
}
