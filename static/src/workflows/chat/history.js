import { deleteConversation, getConversation, listConversations } from "../../api-client.js";

export function mountChatHistory(root, { selectChat, openChat, newChat, editSettings }) {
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

  list.addEventListener("touchstart", ({ target, touches }) => {
    cancelPress();
    const more = target.closest("li")?.querySelector(".chat-history-options");
    if (touches.length !== 1 || !more?.offsetWidth) return;
    press = { start: touches[0] };
    press.timer = setTimeout(() => {
      if (!more.offsetWidth) return;
      press.opened = true;
      more.focus({ preventScroll: true });
      more.click();
    }, 500);
  }, { passive: true });
  list.addEventListener("touchmove", ({ touches: [point] }) => {
    if (press && !press.opened && Math.hypot(point.clientX - press.start.clientX, point.clientY - press.start.clientY) > 10) {
      cancelPress();
    }
  }, { passive: true });
  list.addEventListener("touchcancel", cancelPress);
  list.addEventListener("touchend", (event) => {
    if (press?.opened) event.preventDefault();
    cancelPress();
  });
  list.addEventListener("contextmenu", (event) => {
    if (press || event.pointerType === "touch") event.preventDefault();
  });

  function cancelOpen() {
    opening?.abort();
    opening = null;
  }

  async function open(id) {
    cancelOpen();
    selectChat();
    if (activeId === id) return;
    const request = new AbortController();
    opening = request;
    status.textContent = "";
    try {
      const chat = await getConversation(id, request.signal);
      if (opening === request) openChat(chat);
    } catch (error) {
      if (!request.signal.aborted) status.textContent = error.message;
    } finally {
      if (opening === request) opening = null;
    }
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
      if (activeId === chat.id) newChat();
      else await refresh();
    } catch (error) {
      status.textContent = error.message;
    }
  }

  function render() {
    cancelPress();
    options.hidePopover();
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
      if (activeId === chat.id) select.setAttribute("aria-current", "true");
      select.addEventListener("click", () => open(chat.id));

      const more = document.createElement("button");
      more.type = "button";
      more.className = "chat-history-options";
      more.setAttribute("aria-label", "Options for " + title);
      more.popoverTargetElement = options;
      more.addEventListener("click", () => {
        options.onclick = (event) => {
          if (event.target.tagName !== "BUTTON") return;
          options.hidePopover();
          more.focus();
          if (event.target === settings) editSettings(chat.id, title);
          else remove(chat);
        };
      });
      row.append(select, more);
      list.append(row);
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

  return { refresh, cancelOpen };
}
