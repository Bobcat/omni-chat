import { createConversation, streamMessage } from "../../api-client.js";

function appendMessage(list, role, value) {
  const message = document.createElement("article");
  message.className = `message ${role}`;
  const label = document.createElement("p");
  label.className = "message-role";
  label.textContent = role === "user" ? "You" : "Assistant";
  const paragraph = document.createElement("p");
  paragraph.className = "message-text";
  const text = document.createTextNode(value);
  paragraph.append(text);
  message.append(label, paragraph);
  list.append(message);
  return { message, text };
}

export function mountChat(root) {
  const log = root.querySelector(".chat-log");
  const messages = root.querySelector("#messages");
  const empty = root.querySelector("#empty-chat");
  const form = root.querySelector("#message-form");
  const input = form.querySelector("#message");
  const send = form.querySelector("button");
  const status = root.querySelector("#chat-status");
  const desktop = matchMedia("(pointer: fine)");
  let conversationId;
  let sending = false;

  function updateSend() {
    send.disabled = sending || !input.value.trim();
  }

  input.addEventListener("input", updateSend);
  input.addEventListener("keydown", (event) => {
    if (desktop.matches && event.key === "Enter" && !event.shiftKey && !event.isComposing) {
      event.preventDefault();
      form.requestSubmit();
    }
  });

  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    const draft = input.value;
    const text = draft.trim();
    if (!text || sending) {
      return;
    }

    sending = true;
    input.value = "";
    input.readOnly = true;
    updateSend();
    status.classList.remove("error");
    status.textContent = "Generating a reply…";
    empty.hidden = true;
    const user = appendMessage(messages, "user", text);
    const reply = appendMessage(messages, "assistant", "");
    log.scrollTop = log.scrollHeight;

    try {
      conversationId ??= await createConversation();
      for await (const fragment of streamMessage(conversationId, text)) {
        const follow = log.scrollHeight - log.scrollTop - log.clientHeight < 48;
        reply.text.appendData(fragment);
        if (follow) {
          log.scrollTop = log.scrollHeight;
        }
      }
      status.textContent = "";
    } catch (error) {
      user.message.remove();
      reply.message.remove();
      empty.hidden = messages.querySelector(".message") !== null;
      input.value = draft;
      status.classList.add("error");
      status.textContent = error.message;
    } finally {
      sending = false;
      input.readOnly = false;
      updateSend();
      if (desktop.matches) {
        input.focus({ preventScroll: true });
      }
    }
  });
}
