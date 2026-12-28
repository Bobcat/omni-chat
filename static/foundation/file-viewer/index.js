const textLimit = 256 * 1024;

export function createFileViewer(host) {
  host.classList.add("file-viewer");
  let cancel;

  function clear() {
    cancel?.();
    cancel = null;
    host.replaceChildren();
    host.scrollTo(0, 0);
  }

  function notice(text) {
    const message = document.createElement("div");
    message.className = "file-viewer-notice";
    message.textContent = text;
    host.append(message);
    return message;
  }

  function open(name, blob) {
    clear();
    const { size } = blob;
    const truncated = size > textLimit;
    const unsupported = () => notice(`No preview available for ${name} (${size.toLocaleString()} bytes).`);
    if (!size) return notice("This file is empty.");
    if (/\.pdf$/i.test(name)) {
      const message = notice("Loading PDF…");
      import("./pdf.js").then(({ openPdf }) => {
        if (host.contains(message)) cancel = openPdf(host, blob, message);
      }).catch(() => { message.textContent = "Could not load the PDF viewer."; });
      return;
    }

    const reader = new FileReader();
    cancel = () => reader.abort();
    reader.onerror = () => notice("Could not read the file.");
    reader.onload = () => {
      let text;
      try {
        // A capped prefix can end in the middle of a UTF-8 character.
        text = new TextDecoder("utf-8", { fatal: true }).decode(reader.result, { stream: truncated });
      } catch {
        return unsupported();
      }
      if (/[\x00-\x08\x0b\x0e-\x1a\x1c-\x1f]/.test(text)) return unsupported();
      if (truncated) notice(`Preview limited to the first ${textLimit / 1024} KiB.`);
      const pre = document.createElement("pre");
      pre.textContent = text;
      host.append(pre);
    };
    reader.readAsArrayBuffer(blob.slice(0, textLimit));
  }

  return { open, clear };
}
