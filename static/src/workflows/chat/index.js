import { createConversation, openVoiceSocket, streamMessage } from "../../api-client.js";
import { openAudioCapture } from "./audio-capture.js";
import { AudioPlayback } from "./audio-playback.js";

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

function appendSources(message, sources) {
  const list = document.createElement("ol");
  list.className = "message-sources";
  list.setAttribute("aria-label", "Sources");
  for (const { title, url } of sources) {
    const item = document.createElement("li");
    const link = document.createElement("a");
    link.href = url;
    link.target = "_blank";
    link.rel = "noopener noreferrer";
    link.textContent = title;
    item.append(link);
    list.append(item);
  }
  message.append(list);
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
  const voiceToggle = root.querySelector("#voice-toggle");
  const preview = root.querySelector("#voice-preview");
  const voiceLanguage = root.querySelector("#voice-language");
  voiceLanguage.value = initialVoiceLanguage(voiceLanguage);
  voiceLanguage.addEventListener("change", () => {
    try {
      localStorage.setItem(VOICE_LANGUAGE_KEY, voiceLanguage.value);
    } catch {
      // Keep the choice for this page when storage is unavailable.
    }
  });
  let conversation;
  let sending = false;
  let voice = null;
  let voiceReply = null;

  function getConversation() {
    conversation ??= createConversation().catch((error) => {
      conversation = null;
      throw error;
    });
    return conversation;
  }

  function updateSend() {
    send.disabled = sending || voiceReply !== null || !input.value.trim();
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
    voiceToggle.setAttribute("aria-pressed", "false");
    voiceToggle.textContent = "Start voice";
    voiceLanguage.disabled = false;
    finishInterruptedReply();
    if (!sending || message) setStatus(message, error);
    updateSend();
  }

  function finishInterruptedReply() {
    if (!voiceReply) return;
    if (!voiceReply.reply.text.data.trim()) {
      voiceReply.user.message.remove();
      voiceReply.reply.message.remove();
      empty.hidden = messages.querySelector(".message") !== null;
    } else {
      voiceReply.reply.message.querySelector(".message-role").textContent = "Assistant · Interrupted";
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
        empty.hidden = true;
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
      case "searching":
        if (voiceReply) setStatus("Searching the web…");
        break;
      case "sources":
        if (voiceReply) appendSources(voiceReply.reply.message, event.sources);
        break;
      case "delta":
        if (voiceReply) {
          appendReplyText(voiceReply.reply, event.text);
        }
        break;
      case "done":
        voiceReply = null;
        if (!session.playback.format && !status.classList.contains("error")) setStatus("Listening…");
        updateSend();
        break;
      case "audio_format":
        session.playback.configure(event);
        if (!sending) setStatus("Speaking…");
        break;
      case "audio_segment_end":
        session.playback.segmentEnd(event);
        break;
      case "audio_end":
        session.playback.end(event.response_id);
        break;
      case "playback_pause":
        session.playback.pause(event.response_id);
        break;
      case "playback_resume":
        session.playback.resume(event.response_id);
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
          if (event.text.trim()) {
            reply.reply.text.data = event.text;
            reply.reply.message.querySelector(".message-role").textContent = "Assistant · Interrupted";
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
          voiceReply.user.message.remove();
          voiceReply.reply.message.remove();
          voiceReply = null;
          empty.hidden = messages.querySelector(".message") !== null;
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
    voiceToggle.setAttribute("aria-pressed", "true");
    voiceToggle.textContent = "Stop voice";
    voiceLanguage.disabled = true;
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

  function appendReplyText(reply, fragment) {
    const follow = log.scrollHeight - log.scrollTop - log.clientHeight < 48;
    reply.text.appendData(fragment);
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
      await commitPlaybackBeforeSending(voice);
      const id = await getConversation();
      let searching = false;
      for await (const event of streamMessage(id, text)) {
        if (event.type === "searching") {
          searching = true;
          setStatus("Searching the web…");
        } else if (event.type === "sources") {
          appendSources(reply.message, event.sources);
        } else {
          if (searching) {
            searching = false;
            setStatus("Generating a reply…");
          }
          appendReplyText(reply, event.text);
        }
      }
      setStatus(voice?.ready ? "Listening…" : "");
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
