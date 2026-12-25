import { deleteConversation, getConversation, listConversations } from "../../api-client.js";

export function mountChatHistory(root, { selectChat, openChat, newChat }) {
  const list = root.querySelector("ul");
  const status = root.querySelector("p");
  const dialog = document.querySelector("#delete-dialog");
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

      const removeButton = document.createElement("button");
      removeButton.type = "button";
      removeButton.className = "chat-history-delete";
      removeButton.textContent = "×";
      removeButton.title = "Delete chat";
      removeButton.setAttribute("aria-label", "Delete " + title);
      removeButton.setAttribute("aria-haspopup", "dialog");
      removeButton.setAttribute("aria-controls", dialog.id);
      removeButton.addEventListener("click", () => remove(chat));
      row.append(select, removeButton);
      list.append(row);
    }
  }

  async function refresh(id = activeId, { afterReply = false } = {}) {
    const version = ++refreshVersion;
    activeId = id;
    render();
    try {
      const entries = await listConversations(afterReply ? id : null);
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
