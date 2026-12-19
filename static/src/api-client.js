async function request(path, { method = "GET", body, signal } = {}) {
  const response = await fetch(path, {
    method,
    headers: body === undefined ? {} : { "Content-Type": "application/json" },
    body: body === undefined ? undefined : JSON.stringify(body),
    signal,
  });
  if (!response.ok) {
    const error = await response.json().catch(() => null);
    throw new Error(
      typeof error?.detail === "string" ? error.detail : `Request failed (HTTP ${response.status}).`,
    );
  }
  return response;
}

export async function listModels() {
  const response = await request("/api/models", { signal: AbortSignal.timeout(6000) });
  return response.json();
}

export async function loadModel(model) {
  await request("/api/models/load", { method: "POST", body: { model } });
}

export async function createConversation(model) {
  const response = await request("/api/conversations", {
    method: "POST", body: model ? { model } : undefined,
  });
  const { id } = await response.json();
  return id;
}

export async function listConversations(afterReply) {
  const query = afterReply ? "?" + new URLSearchParams({ after_reply: afterReply }) : "";
  const response = await request("/api/conversations" + query, {
    signal: afterReply ? AbortSignal.timeout(6000) : undefined,
  });
  return response.json();
}

export async function getConversation(id, signal) {
  const response = await request("/api/conversations/" + id, { signal });
  return response.json();
}

export async function deleteConversation(id) {
  await request("/api/conversations/" + id, { method: "DELETE" });
}

export async function selectConversationModel(id, model) {
  await request(`/api/conversations/${id}/model`, { method: "PUT", body: { model } });
}

async function uploadFile(conversationId, route, file, signal) {
  const query = new URLSearchParams({ name: file.name });
  const response = await fetch(`/api/conversations/${conversationId}/${route}?${query}`, {
    method: "POST", body: file, signal,
  });
  if (!response.ok) {
    const error = await response.json().catch(() => null);
    throw new Error(typeof error?.detail === "string" ? error.detail : `Upload failed (HTTP ${response.status}).`);
  }
  return response.json();
}

export function uploadAudio(conversationId, file, signal) {
  return uploadFile(conversationId, "attachments", file, signal);
}

export function uploadCSV(conversationId, file, signal) {
  return uploadFile(conversationId, "files", file, signal);
}

export function fileDownload(conversationId, fileId) {
  return `/api/conversations/${conversationId}/files/${fileId}/download`;
}

export async function getTranscription(conversationId, jobId, signal) {
  const response = await request(`/api/conversations/${conversationId}/jobs/${jobId}`, { signal });
  return response.json();
}

export function transcriptDownload(conversationId, jobId) {
  return `/api/conversations/${conversationId}/jobs/${jobId}/download`;
}

export async function* streamMessage(conversationId, text, requestId, signal, attachmentId = null, controls = {}, dev = false, fileId = null) {
  const query = dev ? "?dev" : "";
  const response = await request(`/api/conversations/${conversationId}/messages${query}`, {
    method: "POST", signal,
    body: {
      text, request_id: requestId, ...controls, ...(attachmentId ? { attachment_id: attachmentId } : {}),
      ...(fileId ? { file_ids: [fileId] } : {}),
    },
  });
  const reader = response.body.pipeThrough(new TextDecoderStream()).getReader();
  let buffered = "";

  try {
    while (true) {
      const { done, value } = await reader.read();
      if (done) {
        throw Object.assign(new Error("The reply ended before it was complete."), { code: "incomplete_reply" });
      }
      buffered += value;

      let newline = buffered.indexOf("\n");
      while (newline !== -1) {
        const event = JSON.parse(buffered.slice(0, newline));
        buffered = buffered.slice(newline + 1);
        if (event.type === "done") {
          return;
        }
        if (event.type === "error") {
          throw Object.assign(new Error(event.message), { code: event.code });
        }
        if (["delta", "model_round", "reasoning_delta", "tool_call", "context_usage", "reply_file", "csv_files"].includes(event.type)
            || (dev && event.type === "pool_trace")) {
          yield event;
        }
        newline = buffered.indexOf("\n");
      }
    }
  } finally {
    await reader.cancel().catch(() => {});
    reader.releaseLock();
  }
}

export function openVoiceSocket(conversationId, language, controls = {}) {
  const url = new URL(`/api/conversations/${conversationId}/voice`, window.location.href);
  url.searchParams.set("language", language);
  for (const [key, value] of Object.entries(controls)) url.searchParams.set(key, value);
  url.protocol = url.protocol === "https:" ? "wss:" : "ws:";
  return new WebSocket(url);
}
