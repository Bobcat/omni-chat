import {
  createConversation, fileDownload, getConversation as readConversation, listModels, openVoiceSocket,
  selectConversationModel, streamMessage, uploadAudio, uploadCSV,
} from "../../api-client.js";
import { openAudioCapture } from "./audio-capture.js";
import { AudioPlayback } from "./audio-playback.js";
import { renderAssistantMarkdown } from "./markdown.js";
import { appendPoolTrace } from "./pool-trace.js";
import { appendReplySources, interruptToolCalls, updateToolCall } from "./tool-activity.js";
import { transcriptionCards } from "./transcription.js";

const VOICE_LANGUAGE_KEY = "omni-chat.voice-language";
const MODEL_LABELS = new Map([
  ["gemma-4-26b-a4b-it-nvidia-nvfp4-vllm-serve", "Gemma 4 26B"],
  ["qwen3.8-27b-nvfp4-vllm-serve", "Qwen 3.8 27B"],
  ["qwen4-35b-a3b-nvfp4", "Qwen 4 35B"],
]);
const REASONING_LABELS = new Map([
  ["none", "Off"], ["disabled", "Off"], ["enabled", "On"], ["minimal", "Minimal"],
  ["low", "Low"], ["medium", "Medium"], ["high", "High"], ["xhigh", "Extra high"], ["max", "Max"],
]);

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
  const attachAudio = form.querySelector("#attach-audio");
  const audioFile = form.querySelector("#audio-file");
  const audioSelection = form.querySelector("#audio-selection");
  const audioEnabled = !attachAudio.hidden;
  const newPrivateChat = form.querySelector("#private-chat");
  const csvControls = form.querySelector("#csv-controls");
  const attachCSV = form.querySelector("#attach-csv");
  const csvFile = form.querySelector("#csv-file");
  const csvSelection = form.querySelector("#csv-selection");
  const csvDownload = form.querySelector("#csv-download");
  const tasks = transcriptionCards(updateReply);
  const status = root.querySelector("#chat-status");
  const desktop = matchMedia("(pointer: fine)");
  const preview = root.querySelector("#voice-preview");
  const voiceLanguage = root.querySelector("#voice-language");
  const voiceLanguageCode = root.querySelector(".voice-language-code");
  const modelSelect = root.querySelector("#chat-model");
  const reasoningSelect = root.querySelector("#chat-reasoning");
  const contextMeter = root.querySelector("#context-meter");
  const modelStatus = root.querySelector("#model-status");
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
  let conversationId = null;
  let sending = null;
  let voice = null;
  let voiceReply = null;
  let defaultModel = null;
  let selectedModel = null;
  let availableModels = [];
  let modelControls = {};
  let readingModels = false;
  let modelChange = null;
  let audio = null;
  let contextUsage = null;
  let privateChat = false;
  let csvEnabled = false;
  let csvFiles = [];
  let csvUpload = null;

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

  function selectAudio(selection) {
    audio = selection;
    audioSelection.hidden = !audio;
    audioSelection.querySelector("span").textContent = audio?.file.name ?? "";
  }

  attachAudio.addEventListener("click", () => audioFile.click());
  audioFile.addEventListener("change", () => {
    if (audioFile.files[0]) selectAudio({ file: audioFile.files[0] });
    audioFile.value = "";
  });
  audioSelection.querySelector("button").addEventListener("click", () => selectAudio(null));

  function renderCSVFiles(selected = "") {
    csvSelection.replaceChildren(new Option("No CSV selected", ""),
      ...csvFiles.map(({ name, id }) => new Option(name, id)));
    csvSelection.value = selected;
    updateCSVDownload();
  }

  function updateCSVDownload() {
    const file = csvFiles.find(({ id }) => id === csvSelection.value);
    csvDownload.hidden = !file;
    if (file) csvDownload.href = fileDownload(conversationId, file.id);
    else csvDownload.removeAttribute("href");
  }

  function appendFileLink(message, file) {
    if (!file) return;
    const link = document.createElement("a");
    link.className = "message-file";
    link.href = fileDownload(conversationId, file.id);
    link.download = "";
    link.textContent = file.name;
    message.append(link);
  }

  newPrivateChat.addEventListener("click", () => replaceConversation(null, [], selectedModel, [], true));
  csvSelection.addEventListener("change", updateCSVDownload);
  attachCSV.addEventListener("click", () => csvFile.click());
  csvFile.addEventListener("change", async () => {
    const file = csvFile.files[0];
    csvFile.value = "";
    if (!file || !privateChat || !csvEnabled || csvUpload || sending) return;
    const request = new AbortController();
    csvUpload = request;
    updateAction();
    setStatus("Inspecting CSV…");
    try {
      const id = await getConversation();
      request.signal.throwIfAborted();
      const saved = await uploadCSV(id, file, request.signal);
      request.signal.throwIfAborted();
      csvFiles.push(saved);
      renderCSVFiles(saved.id);
      setStatus("");
    } catch (error) {
      if (!request.signal.aborted) setStatus(error.message, true);
    } finally {
      if (csvUpload === request) {
        csvUpload = null;
        updateAction();
      }
    }
  });

  function activeVoiceReply() {
    const playback = voice?.playbackReply;
    return voiceReply ?? (playback?.finishing ? null : playback);
  }

  function updateAction() {
    const activeReply = activeVoiceReply();
    const mode = sending || activeReply ? "stop" : (privateChat || input.value.trim()) ? "send" : "voice";
    const label = mode === "stop" ? "Stop reply" : mode === "send" ? "Send message"
      : voice ? "Turn off voice mode" : "Turn on voice mode";
    action.dataset.action = mode;
    action.disabled = Boolean(modelChange || voice?.closing || sending?.signal.aborted || activeReply?.finishing
      || csvUpload || (privateChat && !sending && !input.value.trim()));
    action.setAttribute("aria-label", label);
    action.title = label;
    if (mode === "voice") action.setAttribute("aria-pressed", String(Boolean(voice)));
    else action.removeAttribute("aria-pressed");
    voiceLanguage.disabled = Boolean(voice);
    voiceLanguage.closest(".voice-language-picker").hidden = privateChat;
    modelSelect.disabled = Boolean(sending || voice || modelChange || csvUpload || !availableModels.length);
    reasoningSelect.disabled = modelSelect.disabled;
    attachAudio.disabled = Boolean(sending || voice);
    attachAudio.hidden = privateChat || !audioEnabled;
    newPrivateChat.hidden = privateChat || !csvEnabled;
    newPrivateChat.disabled = Boolean(sending || voice || modelChange || input.value.trim() || audio);
    csvControls.hidden = !privateChat;
    attachCSV.hidden = !csvEnabled;
    attachCSV.disabled = Boolean(sending || csvUpload);
    csvSelection.disabled = Boolean(sending || csvUpload || !csvFiles.length);
  }

  function renderModels() {
    const current = selectedModel ?? defaultModel;
    const options = availableModels.map((name) => new Option(MODEL_LABELS.get(name) ?? name, name));
    if (current && !availableModels.includes(current)) {
      const option = new Option(`${MODEL_LABELS.get(current) ?? current} (unavailable)`, current);
      option.disabled = true;
      options.unshift(option);
    } else if (!options.length) {
      options.push(new Option("No models available", ""));
    }
    modelSelect.replaceChildren(...options);
    if (current) modelSelect.value = current;
    renderReasoning(current);
    renderContextUsage();
    updateAction();
  }

  function renderReasoning(model) {
    const controls = modelControls[model];
    const efforts = controls?.reasoning_efforts ?? [];
    const values = efforts.length ? efforts : (controls?.thinking_modes ?? []).filter((mode) => mode !== "default");
    const previous = reasoningSelect.dataset.model === model ? reasoningSelect.value : "";
    reasoningSelect.dataset.model = model ?? "";
    reasoningSelect.dataset.field = efforts.length ? "reasoning_effort" : "thinking";
    reasoningSelect.replaceChildren(
      new Option("Default", ""),
      ...values.map((value) => new Option(REASONING_LABELS.get(value) ?? value, value)),
    );
    reasoningSelect.value = values.includes(previous) ? previous : "";
    reasoningSelect.parentElement.hidden = !values.length;
  }

  function replyControls() {
    return reasoningSelect.value ? { [reasoningSelect.dataset.field]: reasoningSelect.value } : {};
  }

  async function refreshModels() {
    if (readingModels) return;
    readingModels = true;
    try {
      const models = await listModels();
      defaultModel = models.default_model;
      availableModels = models.models;
      modelControls = models.model_controls;
      csvEnabled = models.csv_attachments === true;
      modelStatus.textContent = "";
    } catch {
      availableModels = [];
      modelControls = {};
      csvEnabled = false;
      modelStatus.textContent = "Model list unavailable. Reload to try again.";
    } finally {
      readingModels = false;
      renderModels();
    }
  }

  modelSelect.addEventListener("change", async () => {
    const next = modelSelect.value;
    if (conversationId === null) {
      selectedModel = next;
      renderReasoning(next);
      return;
    }
    const change = selectConversationModel(conversationId, next);
    modelChange = change;
    updateAction();
    try {
      await change;
      if (modelChange === change) selectedModel = next;
    } catch (error) {
      if (modelChange === change) {
        setStatus(error.message, true);
        void refreshModels();
      }
    } finally {
      if (modelChange === change) {
        modelChange = null;
        renderModels();
      }
    }
  });
  window.addEventListener("focus", refreshModels);
  void refreshModels();

  function getConversation() {
    if (conversation) return conversation;
    const pending = createConversation(selectedModel, privateChat).then((id) => {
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

  function updateVoiceLanguageTitle() {
    voiceLanguage.title = `Spoken language: ${voiceLanguage.selectedOptions[0].textContent}`;
    voiceLanguageCode.textContent = voiceLanguage.value === "auto" ? "Auto" : voiceLanguage.value.toUpperCase();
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
    if (!voiceReply.reply.text.data.trim() && !voiceReply.reply.toolActivity) {
      voiceReply.user.message.remove();
      voiceReply.reply.message.remove();
    } else {
      markReply(voiceReply.reply, "Interrupted");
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
        log.scrollTop = log.scrollHeight;
        setStatus("Generating a reply…");
        updateAction();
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
        if (voiceReply) updateReply(() => {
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
          reply.reply.text.data = event.text;
          if (event.text.trim() || reply.reply.toolActivity) {
            markReply(reply.reply, "Interrupted");
          } else {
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
          if (voiceReply.reply.toolActivity) {
            interruptToolCalls(voiceReply.reply);
            voiceReply.reply.text.data = "";
            markReply(voiceReply.reply, "Failed");
          } else {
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
    if (privateChat) return;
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
    const selection = audio;
    const file = csvFiles.find(({ id }) => id === csvSelection.value);
    if (!text || sending || csvUpload || modelChange || activeVoiceReply() || voice?.closing || (selection && voice)) {
      return;
    }
    if (file && !csvEnabled) {
      setStatus("CSV inspection is unavailable. Clear the selection to send text alone.", true);
      return;
    }

    const request = new AbortController();
    sending = request;
    selectAudio(null);
    input.value = "";
    input.readOnly = true;
    updateAction();
    status.classList.remove("error");
    status.textContent = selection ? "Uploading audio…" : "Generating a reply…";
    const user = appendMessage(messages, "user", text);
    appendFileLink(user.message, file);
    const reply = appendMessage(messages, "assistant", "");
    if (!privateChat) reply.content.classList.add("message-markdown");
    log.scrollTop = log.scrollHeight;

    let answer = "";
    let id = null;
    let accepted = false;
    let output = null;
    let renderFrame = null;
    const renderReply = () => {
      renderFrame = null;
      if (!request.signal.aborted) {
        updateReply(() => {
          if (privateChat) reply.text.data = answer;
          else reply.content.replaceChildren(renderAssistantMarkdown(answer));
        });
      }
    };

    try {
      await settleVoicePlayback(voice);
      request.signal.throwIfAborted();
      id = await getConversation();
      if (selection && !selection.id) {
        const uploaded = await uploadAudio(id, selection.file, request.signal);
        selection.id = uploaded.id;
      }
      request.signal.throwIfAborted();
      setStatus("Generating a reply…");
      for await (const event of streamMessage(id, text, request.signal, selection?.id, replyControls(), dev, file?.id)) {
        request.signal.throwIfAborted();
        if (event.type === "tool_call" && event.job_id) {
          accepted = true;
          tasks.watch(id, { id: event.job_id, name: selection?.file.name, state: "pending" }, reply);
        } else if (event.type === "tool_call" && event.name !== "transcribe_audio") {
          updateReply(() => updateToolCall(reply, event));
        } else if (event.type === "pool_trace") {
          updateReply(() => appendPoolTrace(reply, event.exchanges));
        } else if (event.type === "context_usage") {
          contextUsage = event;
          renderContextUsage();
        } else if (event.type === "reply_file") {
          output = event.file;
        } else if (event.type === "delta") {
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
        if (!privateChat) appendReplySources(reply);
        if (output) appendFileLink(reply.message, output);
        appendMessageCopy(reply.message, answer);
      });
      if (output) csvFiles.push(output);
      if (file || output) renderCSVFiles();
      onHistoryChange(id);
      setStatus(voice?.ready ? "Listening…" : "");
    } catch (error) {
      if (!accepted && id && selection?.id && sending === request) {
        const saved = await readConversation(id, AbortSignal.timeout(3000)).catch(() => null);
        if (sending !== request) return;
        const job = saved?.jobs?.find(({ attachment_id }) => attachment_id === selection.id);
        if (job) {
          accepted = true;
          tasks.watch(id, job, reply);
        }
      }
      if (accepted && sending === request) {
        reply.content.replaceChildren(renderAssistantMarkdown(answer));
        appendReplySources(reply);
        appendMessageCopy(reply.message, answer);
        onHistoryChange(id);
        setStatus(request.signal.aborted ? "Reply stopped. Audio transcription is still running." : error.message,
          !request.signal.aborted);
        return;
      }
      if (request.signal.aborted) {
        if (sending === request) {
          user.message.remove();
          reply.message.remove();
          input.value = draft;
          selectAudio(selection);
          setStatus(voice?.ready ? "Listening…" : "Reply stopped.");
        }
        return;
      }
      if (reply.toolActivity || reply.hasPoolTrace) {
        interruptToolCalls(reply);
        reply.content.replaceChildren();
        markReply(reply, "Failed");
      } else {
        user.message.remove();
        reply.message.remove();
      }
      input.value = draft;
      selectAudio(selection);
      status.classList.add("error");
      status.textContent = error.message;
      void refreshModels();
    } finally {
      if (renderFrame !== null) cancelAnimationFrame(renderFrame);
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

  function replaceConversation(id, turns, model, jobs = [], privateMode = false, files = []) {
    sending?.abort();
    sending = null;
    csvUpload?.abort();
    csvUpload = null;
    conversation = id === null ? null : Promise.resolve(id);
    conversationId = id;
    privateChat = Boolean(privateMode);
    csvFiles = files.filter(({ format }) => format === "csv");
    renderCSVFiles();
    selectedModel = model;
    contextUsage = null;
    modelChange = null;
    input.value = "";
    selectAudio(null);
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
      const reply = appendMessage(messages, "assistant", privateChat ? turn.assistant : "");
      if (!privateChat) {
        reply.content.classList.add("message-markdown");
        reply.content.replaceChildren(renderAssistantMarkdown(turn.assistant));
      }
      for (const event of turn.tool_activity) {
        if (event.name !== "transcribe_audio") updateToolCall(reply, event);
      }
      if (turn.interrupted) {
        interruptToolCalls(reply);
        markReply(reply, "Interrupted");
      }
      if (!privateChat) appendReplySources(reply);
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
    restoreConversation: (chat) => replaceConversation(chat.id, chat.turns, chat.model, chat.jobs, chat.private, chat.files),
  };
}
