import { deleteConversation, getConversation, listConversations } from "../../api-client.js";

export function mountChatHistory(root, { selectChat, openChat, newChat, editSettings }) {
  const list = root.querySelector("ul");
  const status = root.querySelector("p");
  const dialog = document.querySelector("#delete-dialog");
  const options = document.querySelector("#chat-options");
  let chats = [];
  let activeId = null;
  let refreshVersion = 0;
  let opening = null;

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
    options.hidePopover();
    list.replaceChildren();
    for (const chat of chats) {
      const title = chat.title || "New chat";
      const row = document.createElement("li");
      row.classList.toggle("active", activeId === chat.id);

      const select = document.createElement("button");
      select.type = "button";
      select.className = "chat-history-open";
      select.innerHTML = '<svg class="chat-history-icon" aria-hidden="true" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"><path d="M20 11.5a7.5 7.5 0 0 1-7.5 7.5H5l1.5-3.5a7.5 7.5 0 1 1 13.5-4Z"/></svg><span class="link-text"></span>';
      select.lastElementChild.textContent = title;
      select.title = title;
      select.setAttribute("aria-label", title);
      if (activeId === chat.id) select.setAttribute("aria-current", "true");
      select.addEventListener("click", () => open(chat.id));

      const more = document.createElement("button");
      more.type = "button";
      more.className = "chat-history-options";
      more.textContent = "⋯";
      more.setAttribute("aria-label", "Options for " + title);
      more.popoverTargetElement = options;
      more.addEventListener("click", () => {
        options.onclick = (event) => {
          if (event.target.tagName !== "BUTTON") return;
          options.hidePopover();
          more.focus();
          if (event.target === options.firstElementChild) editSettings(chat.id, title);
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
