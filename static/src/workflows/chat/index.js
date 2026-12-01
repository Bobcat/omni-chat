import { createConversation, openVoiceSocket, streamMessage } from "../../api-client.js";
import { openAudioCapture } from "./audio-capture.js";
import { AudioPlayback } from "./audio-playback.js";
import { renderAssistantMarkdown } from "./markdown.js";
import { appendReplySources, interruptToolCalls, updateToolCall } from "./tool-activity.js";

const VOICE_LANGUAGE_KEY = "omni-chat.voice-language";

function initialVoiceLanguage(select) {
  const supported = new Set(Array.from(select.options, (option) => option.value));
  try {
    const saved = localStorage.getItem(VOICE_LANGUAGE_KEY);
    if (supported.has(saved)) return saved;
  } catch {
    // Browser preferences still work with storage disabled.
  }

  const preferred = navigator.languages?.length ? navigator.languages : [navigator.language];
  for (const locale of preferred) {
    const code = locale?.toLowerCase().split("-")[0];
    const language = code === "nb" ? "no" : code;
    if (supported.has(language)) return language;
  }
  return "auto";
}

function appendMessage(list, role, value) {
  const message = document.createElement("article");
  message.className = `message ${role}`;
  const label = document.createElement("p");
  label.className = "message-role visually-hidden";
  label.textContent = role === "user" ? "You" : "Assistant";
  const content = document.createElement("div");
  content.className = "message-text";
  const text = document.createTextNode(value);
  content.append(text);
  message.append(label, content);
  list.append(message);
  return { message, text, content };
}

export function mountChat(root) {
  const log = root.querySelector(".chat-log");
  const messages = root.querySelector("#messages");
  const form = root.querySelector("#message-form");
  const input = form.querySelector("#message");
  const send = form.querySelector("#send-message");
  const status = root.querySelector("#chat-status");
  const desktop = matchMedia("(pointer: fine)");
  const voiceToggle = root.querySelector("#voice-toggle");
  const preview = root.querySelector("#voice-preview");
  const voiceLanguage = root.querySelector("#voice-language");
  voiceLanguage.value = initialVoiceLanguage(voiceLanguage);
  updateVoiceLanguageTitle();
  voiceLanguage.addEventListener("change", () => {
    updateVoiceLanguageTitle();
    try {
      localStorage.setItem(VOICE_LANGUAGE_KEY, voiceLanguage.value);
    } catch {
      // Keep the choice for this page when storage is unavailable.
    }
  });
  let conversation;
  let sending = null;
  let voice = null;
  let voiceReply = null;

  function getConversation() {
    if (conversation) return conversation;
    const pending = createConversation().catch((error) => {
      if (conversation === pending) conversation = null;
      throw error;
    });
    conversation = pending;
    return conversation;
  }

  function updateSend() {
    send.hidden = !input.value.trim();
    send.disabled = Boolean(sending || voiceReply !== null || send.hidden);
  }

  function updateVoiceLanguageTitle() {
    voiceLanguage.title = `Spoken language: ${voiceLanguage.selectedOptions[0].textContent}`;
  }

  function setVoiceControls(active) {
    const label = active ? "Stop voice mode" : "Use voice mode";
    voiceToggle.setAttribute("aria-label", label);
    voiceToggle.setAttribute("aria-pressed", String(active));
    voiceToggle.title = label;
    voiceLanguage.disabled = active;
  }

  function markReply(reply, outcome) {
    const label = reply.message.querySelector(".message-role");
    label.textContent = `Assistant · ${outcome}`;
    label.classList.remove("visually-hidden");
  }

  function setStatus(text, error = false) {
    status.classList.toggle("error", error);
    status.textContent = text;
  }

  function stopVoice(message = "", error = false) {
    const session = voice;
    voice = null;
    session?.stopCapture?.();
    session?.playbackReply?.confirm(false);
    session?.playback?.close();
    session?.socket?.close();
    preview.textContent = "";
    setVoiceControls(false);
    finishInterruptedReply();
    if (!sending || message) setStatus(message, error);
    updateSend();
  }

  function finishInterruptedReply() {
    if (!voiceReply) return;
    interruptToolCalls(voiceReply.reply);
    if (!voiceReply.reply.text.data.trim() && !voiceReply.reply.toolActivity) {
      voiceReply.user.message.remove();
      voiceReply.reply.message.remove();
    } else {
      markReply(voiceReply.reply, "Interrupted");
    }
    voiceReply = null;
  }

  function sendPlaybackReport(session, type, id, playedThrough) {
    if (session.socket?.readyState === WebSocket.OPEN) {
      session.socket.send(JSON.stringify({ type, response_id: id, played_through: playedThrough }));
    }
  }

  async function commitPlaybackBeforeSending(session) {
    const reply = session?.playbackReply;
    if (!reply) return;
    if (session.socket.readyState !== WebSocket.OPEN) throw new Error("Voice connection closed.");
    if (!reply.finishing) {
      reply.finishing = true;
      const playedThrough = session.playback.stop(reply.responseId) ?? 0;
      sendPlaybackReport(session, "cancel_reply", reply.responseId, playedThrough);
    }
    if (!(await reply.committed)) throw new Error("Voice connection closed.");
  }

  function onVoiceEvent(session, event) {
    if (voice !== session) {
      return;
    }
    switch (event.type) {
      case "voice_ready":
        session.ready = true;
        setStatus("Listening…");
        break;
      case "transcript":
        preview.textContent = event.text;
        break;
      case "spoken_turn":
        if (event.audio) session.playback.begin(event.response_id);
        voiceReply = {
          responseId: event.response_id,
          user: appendMessage(messages, "user", event.text),
          reply: appendMessage(messages, "assistant", ""),
        };
        if (event.audio) {
          session.playbackReply = voiceReply;
          const reply = voiceReply;
          reply.committed = new Promise((resolve) => { reply.confirm = resolve; });
        }
        log.scrollTop = log.scrollHeight;
        setStatus("Generating a reply…");
        updateSend();
        break;
      case "tool_call":
        if (voiceReply) updateReply(() => updateToolCall(voiceReply.reply, event));
        break;
      case "delta":
        if (voiceReply) {
          updateReply(() => voiceReply.reply.text.appendData(event.text));
        }
        break;
      case "done":
        if (voiceReply) updateReply(() => appendReplySources(voiceReply.reply));
        voiceReply = null;
        if (!session.playback.format && !status.classList.contains("error")) setStatus("Listening…");
        updateSend();
        break;
      case "audio_format":
        session.playback.configure(event);
        if (!sending) setStatus("Speaking · mic on");
        break;
      case "audio_segment_end":
        session.playback.segmentEnd(event);
        break;
      case "audio_end":
        session.playback.end(event.response_id);
        break;
      case "playback_pause":
        session.playback.pause(event.response_id);
        if (!sending) setStatus("Listening…");
        break;
      case "playback_resume":
        session.playback.resume(event.response_id);
        if (!sending && session.playback.format) setStatus("Speaking · mic on");
        break;
      case "interrupted": {
        const reply = session.playbackReply;
        if (reply?.responseId === event.response_id) {
          if (!reply.finishing) {
            reply.finishing = true;
            const playedThrough = session.playback.stop(event.response_id) ?? 0;
            sendPlaybackReport(session, "playback_stopped", event.response_id, playedThrough);
          }
        } else if (voiceReply?.responseId === event.response_id) {
          finishInterruptedReply();
        }
        if (!sending) setStatus("Listening…");
        updateSend();
        break;
      }
      case "playback_committed": {
        const reply = session.playbackReply;
        if (reply?.responseId !== event.response_id) break;
        session.playback.clear(event.response_id);
        if (event.interrupted) {
          interruptToolCalls(reply.reply);
          reply.reply.text.data = event.text;
          if (event.text.trim() || reply.reply.toolActivity) {
            markReply(reply.reply, "Interrupted");
          } else {
            reply.reply.message.remove();
          }
        }
        if (voiceReply === reply) voiceReply = null;
        reply.confirm(true);
        session.playbackReply = null;
        if (!sending && !status.classList.contains("error")) setStatus("Listening…");
        updateSend();
        break;
      }
      case "audio_cancel":
        session.playback.clear(event.response_id);
        break;
      case "audio_error":
        session.playback.clear(event.response_id);
        if (!sending) setStatus("Speech synthesis failed.", true);
        break;
      case "error":
        if (voiceReply) {
          if (!input.value.trim()) input.value = voiceReply.user.text.data;
          if (voiceReply.reply.toolActivity) {
            interruptToolCalls(voiceReply.reply);
            voiceReply.reply.text.data = "";
            markReply(voiceReply.reply, "Failed");
          } else {
            voiceReply.user.message.remove();
            voiceReply.reply.message.remove();
          }
          voiceReply = null;
        }
        setStatus(event.message, true);
        updateSend();
        break;
      case "voice_error":
        stopVoice(event.message, true);
        break;
    }
  }

  voiceToggle.addEventListener("click", async () => {
    if (voice) {
      const session = voice;
      if (session.closing) return;
      session.closing = true;
      session.stopCapture?.();
      session.stopCapture = null;
      try {
        await commitPlaybackBeforeSending(session);
      } catch (error) {
        if (voice === session) stopVoice(error.message, true);
        return;
      }
      if (voice === session) stopVoice();
      return;
    }
    const session = { socket: null, ready: false, stopCapture: null, playback: null };
    voice = session;
    setVoiceControls(true);
    setStatus("Starting voice…");

    try {
      session.playback = new AudioPlayback((id, playedThrough) => {
        if (session.playbackReply?.responseId === id) session.playbackReply.finishing = true;
        sendPlaybackReport(session, "playback_ended", id, playedThrough);
      }, (id, playedThrough) => {
        sendPlaybackReport(session, "playback_progress", id, playedThrough);
      });
      await Promise.all([
        session.playback.unlock(),
        openAudioCapture((buffer) => {
          if (voice === session && session.ready && session.socket?.readyState === WebSocket.OPEN) {
            session.socket.send(buffer);
          }
        }).then((stop) => {
          if (voice === session) session.stopCapture = stop;
          else stop();
        }),
      ]);
      if (voice !== session) return;
      const id = await getConversation();
      if (voice !== session) return;
      session.socket = openVoiceSocket(id, voiceLanguage.value);
      session.socket.binaryType = "arraybuffer";
      session.socket.addEventListener("message", (event) => {
        if (voice !== session) return;
        if (typeof event.data === "string") onVoiceEvent(session, JSON.parse(event.data));
        else session.playback.append(event.data);
      });
      session.socket.addEventListener("close", () => {
        if (voice === session) {
          stopVoice("Voice connection closed.", true);
        }
      });
    } catch (error) {
      if (voice === session) stopVoice(error.message, true);
      else session.stopCapture?.();
    }
  });

  function updateReply(update) {
    const follow = log.scrollHeight - log.scrollTop - log.clientHeight < 48;
    update();
    if (follow) log.scrollTop = log.scrollHeight;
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
    if (!text || sending || voiceReply) {
      return;
    }

    const request = new AbortController();
    sending = request;
    input.value = "";
    input.readOnly = true;
    updateSend();
    status.classList.remove("error");
    status.textContent = "Generating a reply…";
    const user = appendMessage(messages, "user", text);
    const reply = appendMessage(messages, "assistant", "");
    reply.content.classList.add("message-markdown");
    log.scrollTop = log.scrollHeight;

    let answer = "";
    let renderFrame = null;
    const renderReply = () => {
      renderFrame = null;
      if (!request.signal.aborted) {
        updateReply(() => reply.content.replaceChildren(renderAssistantMarkdown(answer)));
      }
    };

    try {
      await commitPlaybackBeforeSending(voice);
      request.signal.throwIfAborted();
      const id = await getConversation();
      for await (const event of streamMessage(id, text, request.signal)) {
        request.signal.throwIfAborted();
        if (event.type === "tool_call") {
          updateReply(() => updateToolCall(reply, event));
        } else {
          answer += event.text;
          renderFrame ??= requestAnimationFrame(renderReply);
        }
      }
      request.signal.throwIfAborted();
      if (renderFrame !== null) {
        cancelAnimationFrame(renderFrame);
        renderReply();
      }
      updateReply(() => appendReplySources(reply));
      setStatus(voice?.ready ? "Listening…" : "");
    } catch (error) {
      if (request.signal.aborted) return;
      if (reply.toolActivity) {
        interruptToolCalls(reply);
        reply.content.replaceChildren();
        markReply(reply, "Failed");
      } else {
        user.message.remove();
        reply.message.remove();
      }
      input.value = draft;
      status.classList.add("error");
      status.textContent = error.message;
    } finally {
      if (renderFrame !== null) cancelAnimationFrame(renderFrame);
      if (sending === request) {
        sending = null;
        input.readOnly = false;
        updateSend();
        if (desktop.matches) {
          input.focus({ preventScroll: true });
        }
      }
    }
  });

  function newConversation() {
    sending?.abort();
    sending = null;
    conversation = null;
    input.value = "";
    input.readOnly = false;
    stopVoice();
    messages.replaceChildren();
    log.scrollTop = 0;
    if (desktop.matches) input.focus({ preventScroll: true });
  }

  return { newConversation };
}
