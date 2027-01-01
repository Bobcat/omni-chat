async function request(path, { method = "GET", body, signal, headers = {}, keepalive = false } = {}) {
  const file = body instanceof Blob;
  const response = await fetch(path, {
    method,
    headers: body === undefined ? headers : { ...headers, "Content-Type": file ? "application/octet-stream" : "application/json" },
    keepalive,
    body: file ? body : JSON.stringify(body),
    signal,
  });
  if (!response.ok) {
    const error = await response.json().catch(() => null);
    throw Object.assign(new Error(
      typeof error?.detail === "string" ? error.detail : `Request failed (HTTP ${response.status}).`,
    ), { status: response.status });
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

export async function createConversation(model, settings) {
  const response = await request("/api/conversations", {
    method: "POST", body: { model: model || undefined, settings },
  });
  return response.json();
}

export async function getChatSettings(id, signal) {
  const response = await request(`/api/conversations/${id}/settings`, { signal });
  return response.json();
}

export async function saveChatSettings(id, settings) {
  await request(`/api/conversations/${id}/settings`, {
    method: "PUT", body: settings, signal: AbortSignal.timeout(6000),
  });
}

export async function listConversations() {
  const response = await request("/api/conversations");
  return response.json();
}

export async function renameConversation(id, title) {
  await request(`/api/conversations/${id}/title`, {
    method: "PUT", body: { title }, signal: AbortSignal.timeout(6000),
  });
}

export async function replyStatus(id, requestId) {
  const response = await request(`/api/conversations/${id}/replies/${requestId}/status`, {
    method: "POST", signal: AbortSignal.timeout(6000),
    headers: { "X-Chat-Instance": document.body.dataset.instance },
  });
  return response.json();
}

export async function getConversation(id, signal) {
  const response = await request("/api/conversations/" + id, { signal });
  return response.json();
}

export async function getTurn(id, turnId, signal) {
  const response = await request(`/api/conversations/${id}/turns/${turnId}`, { signal });
  return response.text();
}

export async function deleteLastTurn(id, turnId) {
  const response = await request(`/api/conversations/${id}/turns/${turnId}`, { method: "DELETE" });
  return response.json();
}

export async function deleteConversation(id) {
  await request("/api/conversations/" + id, { method: "DELETE" });
}

export async function syncVoiceCookie(id) {
  await request(`/api/conversations/${id}/voice/cookie`, { method: "POST" });
}

export async function listFiles(id, signal) {
  const response = await request(`/api/conversations/${id}/files`, { signal });
  return response.json();
}

export function fileUrl(id, tree, parts) {
  return `/api/conversations/${encodeURIComponent(id)}/${tree}/${parts.map(encodeURIComponent).join("/")}`;
}

export async function downloadFile(id, tree, path, signal) {
  const response = await request(fileUrl(id, tree, path.split("/")), { signal });
  return { blob: await response.blob(), opened: Number(response.headers.get("X-File-Snapshot")) };
}

export async function uploadFile({ id, session }, file, signal, replace = false) {
  const name = encodeURIComponent(file.name);
  const path = session ? "/api/temporary/input"
    : `/api/conversations/${id}/input/${name}${replace ? "?replace=true" : ""}`;
  const headers = session ? { "X-Temporary-Key": session.key, "X-File-Path": name } : {};
  if (session && replace) headers["X-Replace-File"] = "true";
  try {
    const response = await request(path, { method: "PUT", body: file, signal, headers });
    return await response.json();
  } catch (error) {
    if (error.status) error.message = `“${file.name}” — ${error.message}`;
    throw error;
  }
}

export async function downloadTemporary(session, parts, signal) {
  const response = await request("/api/temporary/output", {
    method: "POST", signal,
    headers: { "X-Temporary-Key": session.key, "X-File-Path": parts.map(encodeURIComponent).join("/") },
  });
  return response.blob();
}

export async function selectConversationModel(id, model) {
  await request(`/api/conversations/${id}/model`, { method: "PUT", body: { model } });
}

export async function* streamMessage(conversationId, text, requestId, signal, controls = {}, dev = false, session = null, model = null, uploads = []) {
  const query = dev ? "?dev" : "";
  const path = session ? "/api/temporary/messages" : `/api/conversations/${conversationId}/messages${query}`;
  const response = await request(path, {
    headers: session ? { "X-Temporary-Key": session.key } : {},
    method: "POST", signal,
    body: { text, request_id: requestId, ...controls, ...(session ? { model } : {}), ...(uploads.length ? { uploads } : {}) },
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
          yield event;
          return;
        }
        if (event.type === "error") {
          throw Object.assign(new Error(event.message), {
            code: event.code, turn_id: event.turn_id, turn_status: event.turn_status,
            files: event.files, unsaved: event.unsaved,
          });
        }
        if (["delta", "model_round", "reasoning_delta", "tool_call", "context_usage"].includes(event.type)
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

export async function startTemporary(replacement) {
  const response = await fetch("/api/temporary/start", {
    method: "POST",
    headers: {
      ...(replacement ? { "X-Replace-Session": replacement } : {}),
      ...(document.body.dataset.publicChat === "1" ? { "X-Temporary-Disclosure": "accepted" } : {}),
    },
  });
  const result = await response.json();
  if (!response.ok && response.status !== 409) throw new Error("Temporary Chat is unavailable.");
  if (response.ok && !result.key) throw new Error("Temporary Chat could not start.");
  if (!result.key && !result.error) throw new Error(result.detail || "Temporary Chat is unavailable.");
  return result;
}

export function endTemporary(session) {
  return request("/api/temporary/end", {
    method: "POST", keepalive: true, headers: { "X-Temporary-Key": session.key },
  });
}

export async function temporaryStatus(session, requestId) {
  const response = await request("/api/temporary/status", {
    method: "POST", signal: AbortSignal.timeout(6000),
    headers: { "X-Temporary-Key": session.key, ...(requestId ? { "X-Reply-Id": requestId } : {}) },
  });
  return response.json();
}
