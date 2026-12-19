import {
  createConversation, fileDownload, getConversation as readConversation, listModels, loadModel, openVoiceSocket,
  selectConversationModel, streamMessage, uploadAudio, uploadCSV,
} from "../../api-client.js";
import { openAudioCapture } from "./audio-capture.js";
import { AudioPlayback } from "./audio-playback.js";
import { languagePicker } from "./language-picker.js";
import { renderAssistantMarkdown } from "./markdown.js";
import { modelLabel, modelPicker } from "./model-picker.js";
import { appendPoolTrace } from "./pool-trace.js";
import {
  appendReplySources, finishReplyActivity, hasReplyActivity, interruptToolCalls,
  startReplyActivity, updateReplyActivity, updateToolCall,
} from "./tool-activity.js";
import { transcriptionCards } from "./transcription.js";

function appendMessageCopy(message, value) {
  if (!value.trim()) return;
  const button = document.createElement("button");
  button.type = "button";
  button.className = "message-copy";
  const label = message.classList.contains("user") ? "Copy message" : "Copy response";
  button.innerHTML = `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor"
    stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
    <path d="M7 16H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v2"/>
    <rect x="7" y="7" width="14" height="14" rx="3"/>
  </svg><svg class="message-copy-check" viewBox="0 0 24 24" fill="none" stroke="currentColor"
    stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
    <path d="m5 12 4 4L19 6"/>
  </svg>`;
  function setLabel(text) {
    button.setAttribute("aria-label", text);
    button.title = text;
  }
  setLabel(label);
  let reset;
  button.addEventListener("click", async () => {
    clearTimeout(reset);
    try {
      await navigator.clipboard.writeText(value);
      button.dataset.copied = "";
      setLabel("Copied");
    } catch {
      delete button.dataset.copied;
      setLabel("Could not copy");
    }
    reset = setTimeout(() => {
      delete button.dataset.copied;
      setLabel(label);
    }, 1400);
  });
  message.append(button);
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
  if (role === "user") appendMessageCopy(message, value);
  list.append(message);
  return { message, text, content };
}

export function mountChat(root, onHistoryChange) {
  const dev = new URLSearchParams(location.search).has("dev");
  const log = root.querySelector(".chat-log");
  const messages = root.querySelector("#messages");
  const form = root.querySelector("#message-form");
  const input = form.querySelector("#message");
  const action = form.querySelector("#composer-action");
  const attachFile = form.querySelector("#attach-file");
  const fileInput = form.querySelector("#attachment-file");
  const attachmentSelection = form.querySelector("#attachment-selection");
  const audioEnabled = attachFile.dataset.audioUpload === "1";
  const tasks = transcriptionCards(updateReply);
  const status = root.querySelector("#chat-status");
  const desktop = matchMedia("(pointer: fine)");
  const mobile = matchMedia("(max-width: 600px), (pointer: coarse)");
  const preview = root.querySelector("#voice-preview");
  const voiceLanguage = languagePicker(form, (language) => {
    if (voice?.ready && !voice.closing && voice.socket.readyState === WebSocket.OPEN) {
      voice.socket.send(JSON.stringify({ type: "set_language", language }));
    }
  });
  const picker = modelPicker(form, changeModel);
  const contextMeter = root.querySelector("#context-meter");
  const modelStatus = root.querySelector("#model-status");
  document.addEventListener("click", (event) => {
    if (contextMeter.open && !contextMeter.contains(event.target)) contextMeter.open = false;
  });
  let conversation;
  let conversationId = null;
  let sending = null;
  let voice = null;
  let voiceReply = null;
  let defaultModel = null;
  let selectedModel = null;
  let availableModels = [];
  let unloadedModels = [];
  let loadableModels = [];
  let lockedModel = null;
  let modelControls = {};
  let modelDisplay = {};
  let readingModels;
  let modelChangeVersion = null;
  let loadingModel = null;
  let modelChangeError = "";
  let modelListError = "";
  let chatVersion = 0;
  let attachment = null;
  let contextUsage = null;
  let csvEnabled = false;

  function renderContextUsage() {
    const shown = contextUsage && contextUsage.model === (selectedModel ?? defaultModel);
    contextMeter.hidden = !shown;
    if (!shown) {
      contextMeter.open = false;
      return;
    }
    const { used, limit } = contextUsage;
    const percent = Math.min(100, 100 * used / limit);
    const label = `${used.toLocaleString()} / ${limit.toLocaleString()} tokens (${Math.round(percent)}%) · last model round`;
    contextMeter.style.setProperty("--context-used", percent);
    contextMeter.querySelector("summary").setAttribute("aria-label", `Context window usage. ${label}`);
    contextMeter.querySelector("summary").title = label;
    contextMeter.querySelector("span").textContent = label;
  }

  function selectAttachment(selection) {
    attachment = selection;
    attachmentSelection.hidden = !attachment;
    attachmentSelection.querySelector("span").textContent = attachment?.name ?? attachment?.file?.name ?? "";
  }

  attachFile.addEventListener("click", () => fileInput.click());
  fileInput.addEventListener("change", () => {
    const file = fileInput.files[0];
    fileInput.value = "";
    if (!file || sending || voice) return;
    const name = file.name.toLowerCase();
    if (csvEnabled && name.endsWith(".csv")) selectAttachment({ kind: "csv", file });
    else if (audioEnabled && name.endsWith(".mp3")) selectAttachment({ kind: "audio", file });
    else {
      setStatus("This file type is unavailable for this chat.", true);
      return;
    }
    setStatus("");
    updateAction();
  });
  attachmentSelection.querySelector("button").addEventListener("click", () => {
    selectAttachment(null);
    updateAction();
  });

  function appendFileLink(message, file) {
    if (!file) return;
    const link = document.createElement("a");
    link.className = "message-file";
    link.href = fileDownload(conversationId, file.id);
    link.download = "";
    link.textContent = file.name;
    message.append(link);
  }

  function activeVoiceReply() {
    const playback = voice?.playbackReply;
    return voiceReply ?? (playback?.finishing ? null : playback);
  }

  function updateAction() {
    const activeReply = activeVoiceReply();
    const mode = sending || activeReply ? "stop"
      : (attachment || input.value.trim()) ? "send"
      : voice ? "stop-listening" : "voice";
    const label = mode === "stop" ? "Stop reply" : mode === "send" ? "Send message"
      : mode === "stop-listening" ? "Stop listening" : "Turn on voice mode";
    action.dataset.action = mode;
    action.disabled = Boolean(modelChangeVersion === chatVersion || voice?.closing || sending?.signal.aborted || activeReply?.finishing
      || (mode === "send" && !input.value.trim()));
    action.setAttribute("aria-label", label);
    action.title = label;
    voiceLanguage.setAvailability({
      hidden: mode === "send" || Boolean(sending) || (mobile.matches && !voice?.ready),
      disabled: Boolean(voice && (!voice.ready || voice.closing)),
    });
    picker.setDisabled(Boolean(sending || voice || (!availableModels.length && !unloadedModels.length)));
    const types = [
      csvEnabled ? ".csv,text/csv" : "", audioEnabled ? ".mp3,audio/mpeg" : "",
    ];
    fileInput.accept = types.filter(Boolean).join(",");
    attachFile.hidden = !fileInput.accept;
    attachFile.disabled = Boolean(sending || voice);
  }

  function renderModels() {
    const loading = loadingModel ? `Loading ${modelLabel(loadingModel, modelDisplay)}…` : "";
    const notice = modelChangeError || modelListError;
    picker.render({ current: selectedModel ?? defaultModel, loaded: availableModels,
      controls: modelControls, display: modelDisplay, unloaded: unloadedModels,
      loadable: loadableModels, locked: lockedModel,
      busy: modelChangeVersion !== null, notice: loading || notice, error: Boolean(modelChangeError) });
    modelStatus.textContent = (modelChangeVersion === chatVersion ? loading : "") || notice;
    modelStatus.classList.toggle("error", Boolean(modelChangeError));
    renderContextUsage();
    updateAction();
  }

  const replyControls = picker.replyControls;

  function refreshModels() {
    if (readingModels) return readingModels;
    readingModels = listModels().then((models) => {
      defaultModel = models.default_model;
      availableModels = models.models;
      modelControls = models.model_controls;
      modelDisplay = models.model_display;
      unloadedModels = models.unloaded_models ?? [];
      loadableModels = models.loadable_models ?? [];
      lockedModel = models.locked_model ?? null;
      csvEnabled = models.csv_attachments === true;
      modelListError = "";
    }).catch(() => {
      availableModels = [];
      modelControls = {};
      modelDisplay = {};
      unloadedModels = [];
      loadableModels = [];
      lockedModel = null;
      csvEnabled = false;
      modelListError = "Model list unavailable. Reload to try again.";
    }).finally(() => {
      readingModels = null;
      renderModels();
    });
    return readingModels;
  }

  async function changeModel(next, needsLoad) {
    if (modelChangeVersion !== null || (!needsLoad && next === (selectedModel ?? defaultModel))) return;
    modelChangeError = "";
    if (conversationId === null && !needsLoad) {
      selectedModel = next;
      renderModels();
      return;
    }
    const version = chatVersion;
    const id = conversationId;
    modelChangeVersion = version;
    loadingModel = needsLoad ? next : null;
    setStatus("");
    renderModels();
    try {
      if (needsLoad) await loadModel(next);
      if (version !== chatVersion) return;
      if (id !== null) await selectConversationModel(id, next);
      if (version === chatVersion) selectedModel = next;
    } catch (error) {
      if (version === chatVersion) modelChangeError = error.message;
    } finally {
      await readingModels;
      await refreshModels();
      loadingModel = null;
      modelChangeVersion = null;
      renderModels();
    }
  }
  window.addEventListener("focus", refreshModels);
  void refreshModels();

  function getConversation() {
    if (conversation) return conversation;
    const pending = createConversation(selectedModel).then((id) => {
      if (conversation === pending) {
        conversationId = id;
        onHistoryChange(id);
      }
      return id;
    }).catch((error) => {
      if (conversation === pending) conversation = null;
      throw error;
    });
    conversation = pending;
    return conversation;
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
    finishInterruptedReply();
    if (!sending || message) setStatus(message, error);
    updateAction();
  }

  function finishInterruptedReply() {
    if (!voiceReply) return;
    interruptToolCalls(voiceReply.reply);
    finishReplyActivity(voiceReply.reply, "Interrupted");
    if (!voiceReply.reply.text.data.trim() && !hasReplyActivity(voiceReply.reply)) {
      voiceReply.user.message.remove();
      voiceReply.reply.message.remove();
    } else {
      appendMessageCopy(voiceReply.reply.message, voiceReply.reply.text.data);
    }
    voiceReply = null;
  }

  function sendPlaybackReport(session, type, id, playedThrough) {
    if (session.socket?.readyState === WebSocket.OPEN) {
      session.socket.send(JSON.stringify({ type, response_id: id, played_through: playedThrough }));
    }
  }

  async function settleVoicePlayback(session) {
    const reply = session?.playbackReply;
    if (!reply) return;
    if (session.socket.readyState !== WebSocket.OPEN) throw new Error("Voice connection closed.");
    if (!reply.finishing) {
      reply.finishing = true;
      const playedThrough = session.playback.stop(reply.responseId) ?? 0;
      sendPlaybackReport(session, "cancel_reply", reply.responseId, playedThrough);
      updateAction();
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
        updateAction();
        break;
      case "transcript":
        preview.textContent = event.text;
        break;
      case "spoken_turn":
        contextUsage = null;
        renderContextUsage();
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
        startReplyActivity(voiceReply.reply, updateReply);
        log.scrollTop = log.scrollHeight;
        setStatus("");
        updateAction();
        break;
      case "model_round":
      case "reasoning_delta":
        if (voiceReply) updateReplyActivity(voiceReply.reply, event);
        break;
      case "tool_call":
        if (voiceReply) updateReply(() => updateToolCall(voiceReply.reply, event));
        break;
      case "delta":
        if (voiceReply) {
          updateReplyActivity(voiceReply.reply, event);
          updateReply(() => voiceReply.reply.text.appendData(event.text));
        }
        break;
      case "done":
        if (voiceReply) updateReply(() => {
          finishReplyActivity(voiceReply.reply);
          appendReplySources(voiceReply.reply);
          if (!session.playbackReply) appendMessageCopy(voiceReply.reply.message, voiceReply.reply.text.data);
        });
        voiceReply = null;
        if (!session.playbackReply) onHistoryChange(conversationId);
        if (!session.playback.format && !status.classList.contains("error")) setStatus("Listening…");
        updateAction();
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
        updateAction();
        break;
      }
      case "playback_committed": {
        const reply = session.playbackReply;
        if (reply?.responseId !== event.response_id) break;
        session.playback.clear(event.response_id);
        if (event.interrupted) {
          interruptToolCalls(reply.reply);
          finishReplyActivity(reply.reply, "Interrupted");
          reply.reply.text.data = event.text;
          if (!event.text.trim() && !hasReplyActivity(reply.reply)) {
            reply.reply.message.remove();
          }
        }
        updateReply(() => appendMessageCopy(reply.reply.message, reply.reply.text.data));
        if (voiceReply === reply) voiceReply = null;
        reply.confirm(true);
        session.playbackReply = null;
        onHistoryChange(conversationId);
        if (!sending && !status.classList.contains("error")) setStatus("Listening…");
        updateAction();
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
          if (hasReplyActivity(voiceReply.reply)) {
            interruptToolCalls(voiceReply.reply);
            voiceReply.reply.text.data = "";
            finishReplyActivity(voiceReply.reply, "Failed");
          } else {
            finishReplyActivity(voiceReply.reply);
            voiceReply.user.message.remove();
            voiceReply.reply.message.remove();
          }
          if (session.playbackReply === voiceReply) {
            session.playback.clear(voiceReply.responseId);
            voiceReply.confirm(false);
            session.playbackReply = null;
          }
          voiceReply = null;
        }
        setStatus(event.message, true);
        updateAction();
        break;
      case "voice_error":
        stopVoice(event.message, true);
        break;
    }
  }

  async function toggleVoice() {
    if (voice) {
      const session = voice;
      if (session.closing) return;
      session.closing = true;
      updateAction();
      session.stopCapture?.();
      session.stopCapture = null;
      try {
        await settleVoicePlayback(session);
      } catch (error) {
        if (voice === session) stopVoice(error.message, true);
        return;
      }
      if (voice === session) stopVoice();
      return;
    }
    const session = { socket: null, ready: false, stopCapture: null, playback: null };
    voice = session;
    updateAction();
    setStatus("Starting voice…");

    try {
      session.playback = new AudioPlayback((id, playedThrough) => {
        if (session.playbackReply?.responseId === id) session.playbackReply.finishing = true;
        sendPlaybackReport(session, "playback_ended", id, playedThrough);
        updateAction();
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
      session.socket = openVoiceSocket(id, voiceLanguage.value, replyControls());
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
  }

  action.addEventListener("click", async () => {
    if (sending) {
      sending.abort();
      updateAction();
      return;
    }
    const reply = activeVoiceReply();
    if (reply) {
      const session = voice;
      try {
        if (session.playbackReply === reply) {
          await settleVoicePlayback(session);
        } else if (session.socket?.readyState === WebSocket.OPEN) {
          reply.finishing = true;
          sendPlaybackReport(session, "cancel_reply", reply.responseId, 0);
          updateAction();
        }
      } catch (error) {
        if (voice === session) stopVoice(error.message, true);
      }
      return;
    }
    if (input.value.trim()) form.requestSubmit();
    else await toggleVoice();
  });

  function updateReply(update) {
    const follow = log.scrollHeight - log.scrollTop - log.clientHeight < 48;
    update();
    if (follow) log.scrollTop = log.scrollHeight;
  }

  input.addEventListener("input", updateAction);
  mobile.addEventListener("change", updateAction);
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
    const selection = attachment;
    const csv = selection?.kind === "csv";
    if (!text || sending || modelChangeVersion === chatVersion || activeVoiceReply() || voice?.closing || (selection && voice)) {
      return;
    }
    if (csv && !csvEnabled) {
      setStatus("CSV attachments are unavailable. Remove the file to send text alone.", true);
      return;
    }

    const request = new AbortController();
    sending = request;
    selectAttachment(null);
    input.value = "";
    input.readOnly = true;
    updateAction();
    status.classList.remove("error");
    status.textContent = selection ? "Uploading file…" : "";
    const user = appendMessage(messages, "user", text);
    const reply = appendMessage(messages, "assistant", "");
    reply.content.classList.add("message-markdown");
    log.scrollTop = log.scrollHeight;

    let answer = "";
    let id = null;
    let requestId = null;
    let toolEvents = 0;
    let accepted = false;
    let output = null;
    let allowReplyLinks = true;
    let renderFrame = null;
    const renderAnswer = () => updateReply(() => {
      reply.content.replaceChildren(renderAssistantMarkdown(answer, { allowLinks: allowReplyLinks }));
    });
    const renderReply = () => {
      renderFrame = null;
      if (!request.signal.aborted) renderAnswer();
    };

    try {
      await settleVoicePlayback(voice);
      request.signal.throwIfAborted();
      id = await getConversation();
      request.signal.throwIfAborted();
      if (selection && !selection.id) {
        const upload = csv ? uploadCSV : uploadAudio;
        Object.assign(selection, await upload(id, selection.file, request.signal));
      }
      request.signal.throwIfAborted();
      if (csv) {
        updateReply(() => appendFileLink(user.message, selection));
      }
      setStatus("");
      updateReply(() => startReplyActivity(reply, updateReply));
      const audioId = csv ? null : selection?.id;
      const csvId = csv ? selection.id : null;
      requestId = crypto.randomUUID();
      for await (const event of streamMessage(id, text, requestId, request.signal, audioId, replyControls(), dev, csvId)) {
        request.signal.throwIfAborted();
        if (event.type === "tool_call") toolEvents += 1;
        if (allowReplyLinks && (event.type === "csv_files" || event.type === "reply_file"
          || (event.type === "tool_call" && event.name === "create_csv" && event.status === "completed"))) {
          allowReplyLinks = false;
          renderAnswer();
        }
        if (event.type === "tool_call" && event.job_id) {
          accepted = true;
          tasks.watch(id, { id: event.job_id, name: selection?.file.name, state: "pending" }, reply);
        } else if (event.type === "tool_call" && event.name !== "transcribe_audio") {
          updateReply(() => updateToolCall(reply, event));
        } else if (event.type === "model_round" || event.type === "reasoning_delta") {
          updateReplyActivity(reply, event);
        } else if (event.type === "pool_trace") {
          updateReply(() => appendPoolTrace(reply, event.exchanges));
        } else if (event.type === "context_usage") {
          contextUsage = event;
          renderContextUsage();
        } else if (event.type === "reply_file") {
          output = event.file;
        } else if (event.type === "delta") {
          updateReplyActivity(reply, event);
          answer += event.text;
          renderFrame ??= requestAnimationFrame(renderReply);
        }
      }
      request.signal.throwIfAborted();
      if (renderFrame !== null) {
        cancelAnimationFrame(renderFrame);
        renderReply();
      }
      updateReply(() => {
        finishReplyActivity(reply);
        appendReplySources(reply);
        if (output) appendFileLink(reply.message, output);
        appendMessageCopy(reply.message, answer);
      });
      onHistoryChange(id);
      setStatus(voice?.ready ? "Listening…" : "");
    } catch (error) {
      if (sending !== request) return;
      if (renderFrame !== null) cancelAnimationFrame(renderFrame);
      const disconnected = request.signal.aborted || error instanceof TypeError
        || error instanceof SyntaxError || error.code === "incomplete_reply";
      let saved = null;
      if (!accepted && requestId && (disconnected || (!csv && selection?.id))) {
        const ready = !disconnected || await onHistoryChange(id, { afterReply: true });
        if (sending !== request) return;
        if (ready) saved = await readConversation(id, AbortSignal.timeout(3000)).catch(() => null);
        if (sending !== request) return;
        const job = !csv && selection?.id && saved?.jobs?.find(({ attachment_id }) => attachment_id === selection.id);
        if (job) {
          accepted = true;
          tasks.watch(id, job, reply);
        }
      }
      if (accepted && sending === request) {
        renderAnswer();
        finishReplyActivity(reply);
        appendReplySources(reply);
        appendMessageCopy(reply.message, answer);
        onHistoryChange(id);
        setStatus(request.signal.aborted ? "Reply stopped. Audio transcription is still running." : error.message,
          !request.signal.aborted);
        return;
      }
      if (disconnected && requestId) {
        if (!saved) {
          renderAnswer();
          interruptToolCalls(reply);
          finishReplyActivity(reply, "Unconfirmed");
          setStatus("Couldn’t check whether this reply was saved. Reopen the chat before resending.", true);
          return;
        }
        const turn = saved.turns.find((entry) => entry.request_id === requestId);
        if (turn) {
          answer = turn.assistant;
          if (saved.files?.some((file) => file.format === "csv")) allowReplyLinks = false;
          renderAnswer();
          updateReply(() => {
            for (const event of turn.tool_activity.slice(toolEvents)) {
              if (event.name !== "transcribe_audio") updateToolCall(reply, event);
            }
            if (turn.interrupted) interruptToolCalls(reply);
            finishReplyActivity(reply, turn.interrupted ? "Interrupted" : "");
            appendReplySources(reply);
            appendFileLink(reply.message, saved.files?.find((file) => file.origin_turn_id === turn.id));
            appendMessageCopy(reply.message, answer);
          });
          setStatus(voice?.ready ? "Listening…" : "");
          return;
        }
      }
      if (request.signal.aborted || (disconnected && requestId)) {
        user.message.remove();
        reply.message.remove();
        input.value = draft;
        selectAttachment(selection);
        if (request.signal.aborted) setStatus(voice?.ready ? "Listening…" : "");
        else setStatus(error.message, true);
        return;
      }
      if (hasReplyActivity(reply)) {
        const contextLimitExceeded = error.code === "context_limit_exceeded";
        renderAnswer();
        updateReply(() => {
          interruptToolCalls(reply);
          finishReplyActivity(reply, "Failed");
          const notice = document.createElement("p");
          notice.className = "reply-notice";
          notice.setAttribute("role", "status");
          notice.textContent = contextLimitExceeded
            ? error.message
            : "OmniChat couldn’t finish this reply. You can try sending the message again.";
          reply.message.append(notice);
          if (reply.hasPoolTrace && !contextLimitExceeded) {
            const details = document.createElement("p");
            details.className = "reply-debug-error";
            details.textContent = error.message;
            reply.message.append(details);
          }
        });
        setStatus(voice?.ready ? "Listening…" : "");
      } else if (reply.hasPoolTrace) {
        reply.content.replaceChildren();
        markReply(reply, "Failed");
      } else {
        user.message.remove();
        reply.message.remove();
      }
      input.value = draft;
      selectAttachment(selection);
      if (!hasReplyActivity(reply)) setStatus(error.message, true);
      void refreshModels();
    } finally {
      if (renderFrame !== null) cancelAnimationFrame(renderFrame);
      if (reply.activity?.clock != null) finishReplyActivity(reply);
      if (sending === request) {
        sending = null;
        input.readOnly = false;
        updateAction();
        if (desktop.matches) {
          input.focus({ preventScroll: true });
        }
      }
    }
  });

  function replaceConversation(id, turns, model, jobs = [], files = []) {
    chatVersion += 1;
    picker.close(false);
    sending?.abort();
    sending = null;
    conversation = id === null ? null : Promise.resolve(id);
    conversationId = id;
    const csvFiles = files.filter(({ format }) => format === "csv");
    const allowLinks = !csvFiles.length;
    const sentFiles = new Set(turns.flatMap((turn) => turn.file_ids ?? []));
    const pendingFile = csvFiles.findLast(({ id, kind }) => kind === "upload" && !sentFiles.has(id));
    selectedModel = model;
    modelChangeError = "";
    contextUsage = null;
    input.value = "";
    selectAttachment(pendingFile ? { ...pendingFile, kind: "csv" } : null);
    tasks.clear();
    input.readOnly = false;
    stopVoice();
    renderModels();
    void refreshModels();
    messages.replaceChildren();
    for (const turn of turns) {
      const user = appendMessage(messages, "user", turn.user);
      for (const fileId of turn.file_ids ?? []) {
        appendFileLink(user.message, csvFiles.find(({ id }) => id === fileId));
      }
      const turnJobs = jobs.filter((job) => job.turn_id === turn.id);
      if (!turn.assistant && !turn.tool_activity.length && !turnJobs.length) continue;
      const reply = appendMessage(messages, "assistant", "");
      reply.content.classList.add("message-markdown");
      reply.content.replaceChildren(renderAssistantMarkdown(turn.assistant, { allowLinks }));
      for (const event of turn.tool_activity) {
        if (event.name !== "transcribe_audio") updateToolCall(reply, event);
      }
      if (turn.interrupted) {
        interruptToolCalls(reply);
        markReply(reply, "Interrupted");
      }
      appendReplySources(reply);
      for (const file of csvFiles) {
        if (file.kind === "output" && file.origin_turn_id === turn.id) appendFileLink(reply.message, file);
      }
      for (const job of turnJobs) tasks.watch(id, job, reply);
      appendMessageCopy(reply.message, turn.assistant);
    }
    log.scrollTop = log.scrollHeight;
    onHistoryChange(id);
    if (desktop.matches) input.focus({ preventScroll: true });
  }

  return {
    newConversation: () => replaceConversation(null, [], null),
    restoreConversation: (chat) => replaceConversation(
      chat.id, chat.turns, chat.model, chat.jobs, chat.files,
    ),
    stopListening: () => { if (voice) stopVoice(); },
  };
}
