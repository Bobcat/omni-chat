import { getTranscription, transcriptDownload } from "../../api-client.js";

export function transcriptionCards(update) {
  const cards = new Map();

  function watch(conversationId, job, reply) {
    if (cards.has(job.id)) return;
    const element = document.createElement("section");
    element.className = "transcription-card";
    const title = document.createElement("strong");
    const detail = document.createElement("div");
    detail.setAttribute("role", "status");
    const meter = document.createElement("progress");
    meter.max = 1;
    meter.setAttribute("aria-label", "Estimated transcription progress");
    meter.hidden = true;
    const download = document.createElement("a");
    download.href = transcriptDownload(conversationId, job.id);
    download.textContent = "Download transcript (.txt)";
    download.hidden = true;
    const summary = document.createElement("p");
    summary.hidden = true;
    element.append(title, detail, meter, download, summary);
    reply.message.append(element);
    const request = new AbortController();
    cards.set(job.id, request);

    function render(state) {
      update(() => {
        title.textContent = state.name || "Audio transcription";
        const complete = state.state === "completed";
        const failed = state.state === "failed";
        const queued = state.phase === "queued" || state.state === "pending";
        const finalizing = !queued && !complete && !failed && state.progress === 1;
        const estimated = !queued && !complete && !failed && !finalizing
          && Number.isFinite(state.progress) && state.progress > 0;
        meter.hidden = !estimated;
        if (estimated) meter.value = Math.max(0, Math.min(1, state.progress));
        download.hidden = !complete;
        const eta = estimated && Number.isFinite(state.eta_remaining_s) && state.eta_remaining_s > 0
          ? ` · about ${Math.max(1, Math.ceil(state.eta_remaining_s / 60))} min left` : "";
        const progress = estimated ? ` · about ${Math.round(meter.value * 100)}%${eta}` : "";
        detail.textContent = failed ? state.error || "Transcription failed."
          : complete ? "Transcript ready"
          : queued ? "Queued for transcription"
          : finalizing ? "Preparing transcript download…"
          : `${state.message || "Transcription in progress"}${progress}`;
        summary.hidden = !complete;
        summary.textContent = !complete ? "" : state.summary || (state.summary_failed
          ? "Summary unavailable." : "Preparing a short summary…");
      });
    }

    function finished(state) {
      return state.state === "failed" || (state.state === "completed" && (state.summary || state.summary_failed));
    }

    async function poll() {
      if (request.signal.aborted) return;
      try {
        const state = await getTranscription(conversationId, job.id, request.signal);
        if (request.signal.aborted) return;
        render(state);
        if (finished(state)) return;
      } catch {
        if (request.signal.aborted) return;
        detail.textContent = "Waiting for a status update…";
      }
      setTimeout(poll, 1500);
    }

    render(job);
    if (!finished(job)) void poll();
  }

  return {
    watch,
    clear() {
      for (const request of cards.values()) request.abort();
      cards.clear();
    },
  };
}
