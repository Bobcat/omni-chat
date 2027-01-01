import { bindSplitPane } from "../../../foundation/spa-foundation/index.js";
import {
  createConversation, deleteLastTurn, getConversation as readConversation, listModels, loadModel,
  openVoiceSocket, replyStatus, selectConversationModel, streamMessage, syncVoiceCookie, temporaryStatus,
} from "../../api-client.js";
import { temporaryChat } from "./temporary.js";
import { uploadPicker } from "./uploads.js";
import { mountPanes } from "./panes.js";
import { openAudioCapture } from "./audio-capture.js";
import { AudioPlayback } from "./audio-playback.js";
import { languagePicker } from "./language-picker.js";
import { renderAssistantMarkdown, renderUserCode } from "./markdown.js";
import { modelLabel, modelPicker } from "./model-picker.js";
import {
  finishReplyActivity, hasReplyActivity, interruptToolCalls,
  restoreToolCalls, startReplyActivity, updateReplyActivity, updateToolCall,
} from "./tool-activity.js";

function copyButton(label, value, iconOnly = false) {
  const button = document.createElement("button");
  button.type = "button";
  if (iconOnly) button.innerHTML = `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor"
    stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
    <path d="M7 16H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v2"/>
    <rect x="7" y="7" width="14" height="14" rx="3"/>
  </svg><svg class="message-copy-check" viewBox="0 0 24 24" fill="none" stroke="currentColor"
    stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
    <path d="m5 12 4 4L19 6"/>
  </svg>`;
  function setLabel(text) {
    if (!iconOnly) button.textContent = text;
    button.setAttribute("aria-label", text);
    button.title = text;
  }
  setLabel(label);
  let reset;
  button.addEventListener("click", async () => {
    clearTimeout(reset);
    try {
      await navigator.clipboard.writeText(typeof value === "function" ? value() : value);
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
  return button;
}

function appendMessageCopy(message, value) {
  if (!value.trim()) return;
  const label = message.classList.contains("user") ? "Copy message" : "Copy response";
  const button = copyButton(label, value, true);
  button.className = "message-copy";
  message.append(button);
}

function appendMessage(list, role, value, names = []) {
  const message = document.createElement("article");
  message.className = `message ${role}`;
  const label = document.createElement("p");
  label.className = "message-role visually-hidden";
  label.textContent = role === "user" ? "You" : "Assistant";
  const content = document.createElement("div");
  content.className = "message-text";
  const text = document.createTextNode(value);
  if (role === "user" && value.includes("`")) {
    content.classList.add("message-markdown");
    content.append(renderUserCode(value));
  } else content.append(text);
  message.append(label);
  if (names.length) {
    const files = document.createElement("ul");
    files.className = "sent-files";
    files.setAttribute("aria-label", "Uploaded files");
    const template = document.querySelector("#sent-file").content.firstElementChild;
    for (const name of names) {
      const row = template.cloneNode(true);
      row.querySelector("bdi").textContent = name;
      files.append(row);
    }
    message.append(files);
  }
  message.append(content);
  if (role === "user") appendMessageCopy(message, value);
  list.append(message);
  return { message, text, content };
}

export function mountChat(root, onHistoryChange, { dev, chatSettings, revisit }) {
  const log = root.querySelector(".chat-log");
  const messages = root.querySelector("#messages");
  const removeTurn = root.querySelector("#delete-last-turn");
  const confirmTurn = root.querySelector("#delete-turn");
  removeTurn.remove();
  let deleting = false;
  const form = root.querySelector("#message-form");
  const input = form.querySelector("#message");
  const action = form.querySelector("#composer-action");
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
  const uploads = uploadPicker(form, { mobile, changed: updateAction, notice: setStatus });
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
  function showPane(panel) {
    if (root.hasAttribute("data-wide")) panel.show();
    else panel.showModal();
  }
  const panes = mountPanes(root, {
    dev, chatId: () => conversationId, display: () => modelDisplay, copyButton, showPane, revisit,
  });
  const { inspector, files: chatFiles } = panes;
  bindSplitPane(root.querySelector(".split-handle"), {
    minLeft: 400, minRight: 352, storageKey: "omni-chat.panel-width",
  });
  let composerHeight = 0;
  new ResizeObserver(([entry]) => {
    const height = entry.borderBoxSize[0].blockSize;
    const growth = height - composerHeight;
    composerHeight = height;
    messages.style.setProperty("--composer-height", `${height}px`);
    if (log.scrollHeight - log.clientHeight - log.scrollTop <= growth + 1) log.scrollTop = log.scrollHeight;
  }).observe(root.querySelector(".composer"));
  new ResizeObserver(([entry]) => {
    if (root.hidden) return;
    const wide = !mobile.matches && entry.contentRect.width >= 760;
    if (root.hasAttribute("data-wide") === wide) return;
    root.toggleAttribute("data-wide", wide);
    for (const panel of root.querySelectorAll("#inspector[open], #chat-files[open]")) {
      panel.close();
      showPane(panel);
    }
  }).observe(root);
  document.addEventListener("keydown", event => {
    if (event.key !== "Escape" || event.defaultPrevented || event.isComposing || root.hidden
        || document.querySelector(":modal, :popover-open")) return;
    if (chatFiles.panel.open) chatFiles.panel.requestClose();
    else panes.back(true);
  });
  let readingModels;
  let modelChangeVersion = null;
  let loadingModel = null;
  let modelChangeError = "";
  let modelListError = "";
  let chatVersion = 0;
  let contextUsage = null;
  let temporaryOptions = null;
  let started = false;
  let ended = false;
  let stopRetry;
  const retry = root.querySelector(".temporary-retry");
  const newChat = root.querySelector(".temporary-new");
  newChat.addEventListener("click", () => void navigate());
  const temporary = temporaryChat(root, { mobile, hasChatContent, notice: setStatus, changed(reason) {
    if (reason === "ended" || reason === "departed") {
      replaceConversation(null, [], null);
      ended = true;
      input.readOnly = true;
      setStatus("Temporary Chat ended.");
      newChat.hidden = false;
    } else if (reason === "started") {
      uploads.clear();
      panes.reset();
      if (!temporaryOptions?.models.includes(selectedModel)) selectedModel = temporaryOptions?.default_model ?? null;
      setStatus("");
      onHistoryChange(null);
    }
    input.spellcheck = !temporary.session;
    renderModels();
  } });

  function hasChatContent() {
    return Boolean(messages.childElementCount || input.value || uploads.selected || sending || started);
  }

  async function navigate(saved = null, restored = false) {
    if (temporary.pending || (temporary.session && !await temporary.leave(hasChatContent()))) return false;
    if (!restored) await panes.startChat(saved?.id ?? null);
    if (saved) replaceConversation(saved.id, saved.turns, saved.model);
    else replaceConversation(null, [], null);
    return true;
  }

  temporary.button.addEventListener("click", () => {
    if (temporary.session) void navigate();
    else if (!started && !ended && !sending && !voice && !uploads.selected
      && modelChangeVersion === null && temporaryOptions?.models.length) void temporary.start();
  });

  async function recoverReply(id, session, requestId, request) {
    while (sending === request && (!session || session === temporary.session)) {
      try {
        const result = session ? await temporaryStatus(session, requestId) : await replyStatus(id, requestId);
        if (result.state !== "running" && !result.busy) return result;
        await new Promise((resolve) => setTimeout(resolve, 300));
      } catch (error) {
        if (sending !== request || !session) return null;
        if (error.status === 404) {
          temporary.expire(session);
          return null;
        }
        setStatus("The reply is unconfirmed. Check it before continuing.", true);
        retry.hidden = false;
        await new Promise((resolve) => { stopRetry = resolve; retry.onclick = resolve; });
        retry.hidden = true;
        retry.onclick = stopRetry = null;
      }
    }
    return null;
  }

  function currentModel() {
    return selectedModel ?? (temporary.session ? temporaryOptions?.default_model : defaultModel);
  }

  function renderContextUsage() {
    const shown = contextUsage && contextUsage.model === currentModel();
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

  function activeVoiceReply() {
    const playback = voice?.playbackReply;
    return voiceReply ?? (playback?.finishing ? null : playback);
  }

  function updateAction() {
    chatFiles.button.hidden = conversationId === null || document.body.dataset.files !== "1" || Boolean(temporary.session) || ended;
    removeTurn.hidden = Boolean(sending || voice || deleting || modelChangeVersion === chatVersion);
    uploads.update(ended || (temporary.session && !temporary.session.files), Boolean(sending || temporary.pending || voice));
    temporary.render(Boolean(!uploads.selected && temporaryOptions?.models.length && modelChangeVersion === null),
      started || ended, messages.childElementCount > 0);
    const activeReply = activeVoiceReply();
    const mode = sending || activeReply ? "stop"
      : (input.value.trim() || uploads.selected || temporary.session) ? "send"
      : voice ? "stop-listening" : "voice";
    const label = mode === "stop" ? "Stop reply" : mode === "send" ? "Send message"
      : mode === "stop-listening" ? "Stop listening" : "Start voice chat";
    action.dataset.action = mode;
    action.disabled = Boolean(ended || deleting || temporary.pending || modelChangeVersion === chatVersion
      || voice?.closing || sending?.signal.aborted || activeReply?.finishing
      || (mode === "send" && !input.value.trim()));
    action.setAttribute("aria-label", label);
    action.title = label;
    voiceLanguage.setAvailability({
      hidden: Boolean(temporary.session) || mode === "send" || Boolean(sending) || (mobile.matches && !voice?.ready),
      disabled: Boolean(voice && (!voice.ready || voice.closing)),
    });
    picker.setDisabled(Boolean(ended || temporary.pending || sending || voice || (!availableModels.length && !unloadedModels.length)));
  }

  function renderModels() {
    const loading = loadingModel ? `Loading ${modelLabel(loadingModel, modelDisplay)}…` : "";
    const notice = modelChangeError || modelListError;
    picker.render({ current: currentModel(), loaded: temporary.session ? temporaryOptions?.models ?? [] : availableModels,
      controls: modelControls, display: modelDisplay, unloaded: temporary.session ? [] : unloadedModels,
      loadable: temporary.session ? [] : loadableModels, locked: temporary.session ? null : lockedModel,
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
      chatSettings?.configure(models);
      defaultModel = models.default_model;
      availableModels = models.models;
      modelControls = models.model_controls;
      modelDisplay = models.model_display;
      unloadedModels = models.unloaded_models ?? [];
      loadableModels = models.loadable_models ?? [];
      lockedModel = models.locked_model ?? null;
      temporaryOptions = models.temporary_chat ?? null;
      modelListError = "";
    }).catch(() => {
      availableModels = [];
      modelControls = {};
      modelDisplay = {};
      unloadedModels = [];
      loadableModels = [];
      lockedModel = null;
      temporaryOptions = null;
      modelListError = "Model list unavailable. Reload to try again.";
    }).finally(() => {
      readingModels = null;
      renderModels();
    });
    return readingModels;
  }

  async function changeModel(next, needsLoad) {
    if (modelChangeVersion !== null || (!needsLoad && next === selectedModel)) return;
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
    const pending = createConversation(selectedModel, chatSettings?.preference()).then(async ({ id, model }) => {
      if (conversation === pending) {
        conversationId = id;
        panes.identify(id);
        selectedModel = model;
        onHistoryChange(id);
        if (availableModels.includes(model)) renderModels();
        else await refreshModels();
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

  function replyNotice(reply, message) {
    const notice = document.createElement("p");
    notice.className = "reply-notice";
    notice.setAttribute("role", "status");
    notice.textContent = message;
    reply.message.append(notice);
  }

  function offerDelete(user, id, files) {
    if (!dev || temporary.session || id == null) return;
    removeTurn.dataset.id = id;
    removeTurn.onclick = () => {
      confirmTurn.querySelector(".file-warning").textContent = files === "changed" ? "This turn changed files."
        : files === "unknown" ? "This turn may have changed files." : "";
      confirmTurn.querySelector(".unsaved-warning").hidden = !messages.querySelector(".assistant:not([data-turn-id])");
      confirmTurn.showModal();
    };
    user.append(removeTurn);
  }

  function showOutcome(reply, { status, files, error_code, id, unsaved, message, answer_truncated }, live = true) {
    if (live && (files === "changed" || files === "unknown" || unsaved)) chatFiles.refresh();
    if (id != null) {
      reply.message.dataset.turnId = id;
      offerDelete(reply.message.previousElementSibling, id, files);
    }
    const failed = status === "failed" || unsaved;
    if (!failed && status !== "interrupted") {
      if (answer_truncated) replyNotice(reply, "The answer was cut short because the model reached its output limit.");
      return;
    }
    interruptToolCalls(reply);
    const label = failed ? "Failed" : "Interrupted";
    finishReplyActivity(reply, label);
    if (!hasReplyActivity(reply)) markReply(reply, label);
    const notes = [];
    if (unsaved) {
      notes.push("This reply could not be saved.");
      if (message) notes.push(message);
    } else if (failed) {
      if (error_code === "context_limit_exceeded") {
        notes.push("This request exceeds the model’s context limit. Try sending less text or starting a new chat.");
      } else {
        notes.push(error_code === "timeout" ? "The reply took too long." : "OmniChat couldn’t finish this reply.");
      }
      notes.push("This turn will be left out of later messages.");
    } else if (error_code === "timeout") {
      notes.push("The reply timed out. You can ask to continue.");
    } else if (error_code === "model_error") {
      notes.push("OmniChat couldn’t finish this reply. You can ask to continue.");
    } else if (error_code === "context_limit_exceeded") {
      notes.push("The model reached its context limit. The partial reply stays in this chat.");
    }
    if (files === "changed") notes.push("File changes were saved.");
    if (files === "unknown" || (unsaved && !files)) notes.push("Files may have changed.");
    if (notes.length) replyNotice(reply, notes.join(" "));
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

  function appendReplyActions(reply, text) {
    const timeline = reply.activity?.timeline;
    if (timeline?.querySelector(".reply-reasoning")) {
      const copy = copyButton("Copy reasoning", () =>
        Array.from(timeline.querySelectorAll(".reply-reasoning"), p => p.textContent).join("\n\n"), true);
      copy.className = "reasoning-copy";
      timeline.append(copy);
    }
    appendMessageCopy(reply.message, text);
    if (!temporary.session) inspector?.add(reply.message, conversationId);
  }

  function finishVoiceMessage(reply) {
    const text = reply.text.data;
    if (text.includes("attachment:/output/")) {
      reply.content.classList.add("message-markdown");
      reply.content.replaceChildren(renderAssistantMarkdown(text, conversationId));
    }
    appendReplyActions(reply, text);
  }

  function finishInterruptedReply() {
    if (!voiceReply) return;
    chatFiles.refresh();
    interruptToolCalls(voiceReply.reply);
    finishReplyActivity(voiceReply.reply, "Interrupted");
    if (!voiceReply.reply.text.data.trim() && !hasReplyActivity(voiceReply.reply)) {
      voiceReply.user.message.remove();
      voiceReply.reply.message.remove();
    } else {
      finishVoiceMessage(voiceReply.reply);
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
        void syncVoiceCookie(conversationId).catch(() => setStatus("Could not refresh chat access.", true));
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
        chatFiles.changed(event.file_changes);
        if (voiceReply) updateReply(() => updateToolCall(voiceReply.reply, event));
        break;
      case "delta":
        if (voiceReply) {
          updateReplyActivity(voiceReply.reply, event);
          updateReply(() => voiceReply.reply.text.appendData(event.text));
        }
        break;
      case "done":
        if (session.playbackReply && !event.files) chatFiles.refresh();
        if (voiceReply) updateReply(() => {
          showOutcome(voiceReply.reply, { id: event.turn_id, files: event.files, answer_truncated: event.answer_truncated });
          finishReplyActivity(voiceReply.reply);
          if (!session.playbackReply) finishVoiceMessage(voiceReply.reply);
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
      case "interrupted":
      case "playback_committed": {
        const reply = session.playbackReply ?? voiceReply;
        if (reply?.responseId !== event.response_id) break;
        const turn = event.turn;
        if (turn) {
          if (session.playbackReply) session.playback.clear(event.response_id);
          reply.reply.text.data = turn.assistant;
          if (voiceReply === reply) {
            restoreToolCalls(reply.reply, turn.tool_activity);
            voiceReply = null;
          }
          showOutcome(reply.reply, turn);
          if (turn.status === "interrupted" && !turn.assistant.trim() && !hasReplyActivity(reply.reply)) {
            reply.reply.message.remove();
          } else {
            updateReply(() => finishVoiceMessage(reply.reply));
          }
          reply.confirm?.(true);
          session.playbackReply = null;
          onHistoryChange(conversationId);
        } else if (session.playbackReply) {
          if (!reply.finishing) {
            reply.finishing = true;
            const playedThrough = session.playback.stop(event.response_id) ?? 0;
            sendPlaybackReport(session, "playback_stopped", event.response_id, playedThrough);
          }
        } else {
          finishInterruptedReply();
        }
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
      case "error": {
        const failed = event.response_id && session.playbackReply?.responseId === event.response_id
          ? session.playbackReply : voiceReply;
        if (event.response_id && failed?.responseId !== event.response_id) break;
        if (failed) {
          if (event.turn_status !== "interrupted" && !input.value.trim()) input.value = failed.user.text.data;
          if (event.turn_id != null || event.unsaved) {
            if (event.text != null) failed.reply.text.data = event.text;
            showOutcome(failed.reply, { status: event.turn_status, error_code: event.code, id: event.turn_id,
              files: event.files, unsaved: event.unsaved, message: event.message });
            finishVoiceMessage(failed.reply);
            onHistoryChange(conversationId);
          } else if (hasReplyActivity(failed.reply)) {
            interruptToolCalls(failed.reply);
            failed.reply.text.data = "";
            finishReplyActivity(failed.reply, "Failed");
          } else {
            finishReplyActivity(failed.reply);
            failed.user.message.remove();
            failed.reply.message.remove();
          }
          if (session.playbackReply === failed) {
            session.playback.clear(failed.responseId);
            failed.confirm(Boolean(event.unsaved));
            session.playbackReply = null;
          }
          if (voiceReply === failed) voiceReply = null;
        }
        if (event.turn_id == null && !event.unsaved) setStatus(event.message, true);
        else if (!sending && !status.classList.contains("error")) setStatus("Listening…");
        updateAction();
        break;
      }
      case "voice_error":
        stopVoice(event.message, true);
        break;
    }
  }

  async function toggleVoice() {
    if (temporary.session || temporary.pending || ended) return;
    started = true;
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
    const session = temporary.session;
    if (temporary.pending || ended || deleting) return;
    if (!text || sending || modelChangeVersion === chatVersion || activeVoiceReply() || voice?.closing) {
      return;
    }
    started = true;
    const request = new AbortController();
    sending = request;
    input.readOnly = true;
    status.classList.remove("error");
    status.textContent = "";
    updateAction();

    let user, reply;
    let names = [];
    let answer = "";
    let id = null;
    let requestId = null;
    let renderFrame = null;
    const renderAnswer = () => {
      const download = session?.files ? (parts) => temporary.saveFile(session, parts) : null;
      reply.content.replaceChildren(renderAssistantMarkdown(answer, id, download, reply.activity.sources));
    };
    const renderReply = () => {
      renderFrame = null;
      if (!request.signal.aborted) updateReply(renderAnswer);
    };

    try {
      await settleVoicePlayback(voice);
      request.signal.throwIfAborted();
      if (!session) id = await getConversation();
      else if (!currentModel()) throw new Error("Select a loaded model.");
      request.signal.throwIfAborted();
      if (uploads.selected) {
        names = await uploads.send({ id, session }, request.signal, chatFiles.changed).finally(() => void chatFiles.refresh());
      }
      request.signal.throwIfAborted();
      input.value = "";
      uploads.clear();
      user = appendMessage(messages, "user", text, names);
      reply = appendMessage(messages, "assistant", "");
      reply.content.classList.add("message-markdown");
      log.scrollTop = log.scrollHeight;
      updateReply(() => startReplyActivity(reply, updateReply));
      requestId = crypto.randomUUID();
      const capture = !session && dev;
      for await (const event of streamMessage(id, text, requestId, request.signal, replyControls(), capture,
        session, currentModel(), names)) {
        request.signal.throwIfAborted();
        if (capture && (event.type === "model_round" || event.type === "pool_trace")) inspector.record(reply.message, event);
        if (event.type === "done") {
          showOutcome(reply, { id: event.turn_id, files: event.files, answer_truncated: event.answer_truncated });
        } else if (event.type === "tool_call") {
          chatFiles.changed(event.file_changes);
          updateReply(() => updateToolCall(reply, event));
          if (answer && event.sources?.length) renderFrame ??= requestAnimationFrame(renderReply);
        } else if (event.type === "model_round" || event.type === "reasoning_delta") {
          updateReplyActivity(reply, event);
        } else if (event.type === "context_usage") {
          contextUsage = event;
          renderContextUsage();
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
        appendReplyActions(reply, answer);
      });
      if (!session) onHistoryChange(id);
      setStatus(voice?.ready ? "Listening…" : "");
    } catch (error) {
      if (sending !== request) return;
      if (!reply) {
        if (session && error.status === 404) await temporary.check(session);
        if (sending === request && !request.signal.aborted) setStatus(error.message, true);
        return;
      }
      if (renderFrame !== null) cancelAnimationFrame(renderFrame);
      const disconnected = request.signal.aborted || error instanceof TypeError
        || error instanceof SyntaxError || error.code === "incomplete_reply";
      let saved = null;
      if (session && error.code === "session_ended") {
        temporary.expire(session);
        return;
      }
      if (session && error.status === 404) {
        await temporary.check(session);
        if (sending !== request) return;
      }
      if (disconnected && requestId) {
        saved = await recoverReply(id, session, requestId, request);
        if (sending !== request) return;
        if (saved?.state === "deleted") {
          await refreshTurns("This turn was deleted in another tab. File changes remain.");
          return;
        }
        if (!session) onHistoryChange(id);
        if (saved?.state === "unsaved") {
          updateReply(renderAnswer);
          showOutcome(reply, { unsaved: true, files: saved.files });
          appendReplyActions(reply, answer);
          return;
        }
        if (!["saved", "stopped", "unstarted"].includes(saved?.state)) {
          chatFiles.refresh();
          updateReply(renderAnswer);
          interruptToolCalls(reply);
          finishReplyActivity(reply, "Unconfirmed");
          appendReplyActions(reply, answer);
          setStatus("Couldn’t confirm this reply. Files may have changed. Check the chat before resending.", true);
          return;
        }
        const turn = saved.turns.find((entry) => entry.request_id === requestId);
        if (turn) {
          answer = turn.assistant;
          updateReply(() => {
            restoreToolCalls(reply, turn.tool_activity);
            renderAnswer();
            if (turn.status === "completed") finishReplyActivity(reply);
            showOutcome(reply, turn);
            appendReplyActions(reply, answer);
          });
          setStatus(voice?.ready ? "Listening…" : "");
          return;
        }
      }
      if (request.signal.aborted || (disconnected && requestId)) {
        if (inspector?.keepInterrupted(reply.message)) {
          renderAnswer();
          showOutcome(reply, { status: "interrupted" });
          appendReplyActions(reply, answer);
        } else {
          user.message.remove();
          reply.message.remove();
        }
        input.value = draft;
        uploads.restore(names);
        if (request.signal.aborted) setStatus(voice?.ready ? "Listening…" : "");
        else setStatus(error.message, true);
        return;
      }
      if (error.turn_id != null || error.unsaved || hasReplyActivity(reply)) {
        updateReply(() => {
          renderAnswer();
          showOutcome(reply, { status: error.turn_status ?? "failed", id: error.turn_id, error_code: error.code,
            files: error.files, unsaved: error.unsaved, message: error.message });
          appendReplyActions(reply, answer);
        });
        setStatus(voice?.ready ? "Listening…" : "");
        if (!session && error.turn_id != null) onHistoryChange(id);
      } else {
        user.message.remove();
        reply.message.remove();
      }
      if (error.turn_status !== "interrupted") {
        input.value = draft;
        uploads.restore(names);
      }
      if (error.turn_id == null && !error.unsaved && !hasReplyActivity(reply)) setStatus(error.message, true);
      void refreshModels();
    } finally {
      if (renderFrame !== null) cancelAnimationFrame(renderFrame);
      if (reply?.activity?.clock != null) finishReplyActivity(reply);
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

  confirmTurn.onsubmit = async event => {
    if (event.submitter?.value !== "delete") return;
    const version = chatVersion;
    deleting = true;
    updateAction();
    setStatus("Deleting turn…");
    try {
      const { user, uploads: names } = await deleteLastTurn(conversationId, removeTurn.dataset.id);
      if (version !== chatVersion) return;
      if (!input.value && !uploads.selected) {
        input.value = user;
        uploads.restore(names);
      }
      await refreshTurns("");
    } catch (error) {
      if (version !== chatVersion) return;
      if (error.status === 409) await refreshTurns(error.message);
      else setStatus(error.message, true);
    } finally {
      if (version === chatVersion) {
        deleting = false;
        updateAction();
        if (desktop.matches) input.focus({ preventScroll: true });
      }
    }
  };

  async function refreshTurns(notice) {
    panes.reset({ keepFiles: true });
    chatFiles.refresh();
    const version = chatVersion;
    contextUsage = null;
    renderContextUsage();
    onHistoryChange(conversationId);
    const chat = await readConversation(conversationId).catch(() => null);
    if (version !== chatVersion) return;
    renderTurns(chat?.turns ?? []);
    inspector?.reset(messages);
    setStatus(chat ? notice : "Couldn’t refresh this chat. Copy any draft, then reload the page and open the chat again.", !chat);
  }

  function replaceConversation(id, turns, model) {
    panes.reset();
    inspector?.reset();
    confirmTurn.close();
    deleting = false;
    chatVersion += 1;
    started = id !== null;
    ended = false;
    newChat.hidden = true;
    input.spellcheck = true;
    stopRetry?.();
    retry.hidden = true;
    picker.close(false);
    sending?.abort();
    sending = null;
    uploads.clear();
    conversation = id === null ? null : Promise.resolve(id);
    conversationId = id;
    selectedModel = model;
    modelChangeError = "";
    contextUsage = null;
    input.value = "";
    input.readOnly = false;
    stopVoice();
    renderModels();
    void refreshModels();
    renderTurns(turns);
    onHistoryChange(id);
    if (desktop.matches) input.focus({ preventScroll: true });
  }

  function renderTurns(turns) {
    removeTurn.remove();
    messages.replaceChildren();
    for (const turn of turns) {
      const user = appendMessage(messages, "user", turn.user, turn.uploads);
      if (turn.status !== "failed" && !turn.assistant && !turn.tool_activity.length) {
        offerDelete(user.message, turn.id, turn.files);
        continue;
      }
      const reply = appendMessage(messages, "assistant", "");
      reply.content.classList.add("message-markdown");
      restoreToolCalls(reply, turn.tool_activity);
      reply.content.replaceChildren(renderAssistantMarkdown(turn.assistant, conversationId, null, reply.activity?.sources));
      showOutcome(reply, turn, false);
      appendReplyActions(reply, turn.assistant);
    }
    log.scrollTop = log.scrollHeight;
  }

  return {
    restoreConversation: navigate,
    refreshFiles: chatFiles.refresh,
    stopListening: () => { if (voice) stopVoice(); },
  };
}
