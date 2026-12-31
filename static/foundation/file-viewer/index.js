const textLimit = 256 * 1024;
const rowLimit = 200;
const columnLimit = 40;

function source(text) {
  const pre = document.createElement("pre");
  pre.textContent = text;
  return pre;
}

function formattedJson(text) {
  // Validate first, then change only whitespace. Preserve number literals and duplicate keys.
  JSON.parse(text);
  let indent = "";
  let budget = textLimit * 4;
  const formatted = text.replace(/"(?:\\.|[^"\\])*"|\s+|\{\s*\}|\[\s*\]|[{}[\],:]/g, token => {
    if (token[0] === '"') return token;
    if (token.length > 1) return token.replace(/\s/g, "");
    if (token === ":") return ": ";
    if (/\s/.test(token)) return "";
    const closing = token === "]" || token === "}";
    if (closing) indent = indent.slice(2);
    else if (token !== ",") indent += "  ";
    budget -= indent.length + 1;
    if (budget < 0) throw new RangeError();
    return closing ? "\n" + indent + token : token + "\n" + indent;
  });
  return source(formatted);
}

function csvDelimiter(text) {
  // Only an unambiguous semicolon in the first record overrides the comma.
  let quoted = false;
  let delimiter = ",";
  for (const char of text) {
    if (char === '"') quoted = !quoted;
    if (quoted) continue;
    if (char === ",") return ",";
    if (char === ";") delimiter = ";";
    if (char === "\r" || char === "\n") break;
  }
  return delimiter;
}

function tablePreview(text, delimiter, truncated, notice) {
  // Match at the previous separator. Only quoted fields can contain line breaks.
  const endQuote = truncated ? '(?:"|$)' : '"';
  const field = new RegExp(String.raw`(?:"((?:[^"]|"")*)${endQuote}|([^"\r\n${delimiter}]*))(${delimiter}|\r\n?|\n|$)`, "y");
  const table = document.createElement("table");
  const body = table.createTBody();
  let row = document.createElement("tr");
  let wide = false;
  while (true) {
    const match = field.exec(text);
    if (!match) throw new SyntaxError();
    const [, quoted, plain, separator] = match;
    if (!separator && truncated) break;
    if (row.cells.length < columnLimit) row.insertCell().textContent = plain ?? quoted.replaceAll('""', '"');
    else wide = true;
    if (separator === delimiter) continue;
    body.append(row);
    if (!separator || field.lastIndex === text.length) break;
    if (body.rows.length === rowLimit) {
      notice("Showing the first " + rowLimit + " rows.");
      break;
    }
    row = document.createElement("tr");
  }
  if (!body.rows.length) throw new SyntaxError();
  if (wide) notice("Showing the first " + columnLimit + " columns.");
  return table;
}

// Read only the bounded prefix. DataView rejects truncated headers.
function imageSize(type, buffer) {
  const view = new DataView(buffer);
  const tag = offset => String.fromCharCode(...new Uint8Array(buffer, offset, 4));
  if (type === "png" && view.getUint32(0) === 0x89504e47 && view.getUint32(4) === 0x0d0a1a0a &&
      view.getUint32(8) === 13 && tag(12) === "IHDR") {
    return [view.getUint32(16), view.getUint32(20)];
  }
  if (type === "webp" && tag(0) === "RIFF" && tag(8) === "WEBP") {
    const format = tag(12);
    if (format === "VP8X" && view.getUint32(16, true) === 10) {
      const uint24 = offset => view.getUint16(offset, true) + (view.getUint8(offset + 2) << 16);
      return [1 + uint24(24), 1 + uint24(27)];
    }
    if (format === "VP8L" && view.getUint8(20) === 0x2f) {
      const bits = view.getUint32(21, true);
      return [1 + (bits & 0x3fff), 1 + ((bits >>> 14) & 0x3fff)];
    }
    if (format === "VP8 " && (view.getUint32(22) & 0xffffff) === 0x9d012a) {
      return [view.getUint16(26, true) & 0x3fff, view.getUint16(28, true) & 0x3fff];
    }
  }
  if ((type === "jpg" || type === "jpeg") && view.getUint16(0) === 0xffd8) {
    // Skip metadata segments until the baseline or progressive frame header.
    let at = 2;
    while (view.getUint8(at++) === 0xff) {
      while (view.getUint8(at) === 0xff) at++;
      const marker = view.getUint8(at++);
      const length = view.getUint16(at);
      if (marker >= 0xc0 && marker <= 0xc2 && length >= 8) return [view.getUint16(at + 5), view.getUint16(at + 3)];
      // Only skip length-bearing segments before the frame header.
      if (length < 2 || (marker !== 0xc4 && marker < 0xdb)) break;
      at += length;
    }
  }
  throw new Error();
}

function drawImage(canvas, image, area) {
  const scale = Math.min(1, area.width / image.width, area.height / image.height);
  if (!scale) return;
  const pixels = Math.min(1, scale * devicePixelRatio);
  const w = Math.max(1, Math.round(image.width * pixels));
  const h = Math.max(1, Math.round(image.height * pixels));
  canvas.style.width = image.width * scale + "px";
  canvas.style.height = image.height * scale + "px";
  if (canvas.width === w && canvas.height === h) return;

  // Large single-step reductions can skip thin lines entirely.
  let source = image;
  while (source.width > 2 * w || source.height > 2 * h) {
    const half = new OffscreenCanvas(Math.ceil(source.width / 2), Math.ceil(source.height / 2));
    half.getContext("2d").drawImage(source, 0, 0, half.width, half.height);
    source = half;
  }
  canvas.width = w;
  canvas.height = h;
  canvas.getContext("2d").drawImage(source, 0, 0, w, h);
}

export function createFileViewer(host, { renderMarkdown, htmlPreviewOrigin } = {}) {
  host.classList.add("file-viewer");
  let cancel, pdf, html;

  function clear() {
    cancel?.();
    cancel = null;
    html?.stop();
    html = null;
    pdf?.dispose();
    pdf = null;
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

  function controls(first, second, select) {
    const modes = document.createElement("div");
    modes.className = "file-modes";
    for (const name of [first, second]) {
      const button = document.createElement("button");
      button.type = "button";
      button.textContent = name;
      button.setAttribute("aria-pressed", String(name === first));
      button.onclick = () => {
        for (const item of modes.querySelectorAll("[aria-pressed]")) item.setAttribute("aria-pressed", String(item === button));
        select(name === first);
      };
      modes.append(button);
    }
    return modes;
  }

  function show(label, preview, text) {
    const raw = source(text);
    raw.hidden = true;
    const modes = controls(label, "Source", formatted => {
      preview.hidden = !formatted;
      raw.hidden = formatted;
      host.scrollTo(0, 0);
    });
    host.append(modes, preview, raw);
  }

  async function showImage(name, type, blob, header) {
    const message = notice("Loading image…");
    let bitmap;
    try {
      const [w, h] = imageSize(type, header);
      if (!w || !h) throw new Error();
      if (Math.max(w, h) > 8192 || w * h > 4096 * 4096) {
        message.textContent = "This image is too large to preview.";
        return;
      }
      bitmap = await createImageBitmap(blob);
      if (!host.contains(message)) return bitmap.close();
      const { width, height } = bitmap;
      // The decoder may rotate the image according to its EXIF orientation.
      if (!((width === w && height === h) || (width === h && height === w))) throw new Error();
      const canvas = document.createElement("canvas");
      canvas.width = canvas.height = 0;
      canvas.role = "img";
      canvas.ariaLabel = name;
      const frame = document.createElement("div");
      frame.className = "image-frame";
      frame.tabIndex = 0;
      frame.append(canvas);
      function paint(area) {
        if (!host.contains(frame)) return;
        try {
          drawImage(canvas, bitmap, area);
        } catch {
          clear();
          notice("Could not display this image.");
        }
      }
      const observer = new ResizeObserver(([entry]) => paint(entry.contentRect));
      const modes = controls("Fit", "Actual size", fit => {
        canvas.style.width = canvas.style.height = 0;
        observer.disconnect();
        if (fit) observer.observe(frame);
        else paint(bitmap);
      });
      modes.append(`${width} × ${height}`);
      message.replaceWith(modes, frame);
      observer.observe(frame);
      cancel = () => {
        observer.disconnect();
        bitmap.close();
        canvas.width = canvas.height = 0;
      };
    } catch {
      bitmap?.close();
      message.textContent = "Could not display this image.";
    }
  }

  function open(name, blob, { keepPosition = false } = {}) {
    const position = keepPosition ? pdf?.position() : undefined;
    const top = keepPosition ? host.scrollTop : 0;
    clear();
    const { size } = blob;
    const truncated = size > textLimit;
    const unsupported = () => notice(`No preview available for ${name} (${size.toLocaleString()} bytes).`);
    if (!size) return notice("This file is empty.");
    if (/\.pdf$/i.test(name)) {
      const message = notice("Loading PDF…");
      import("./pdf.js").then(({ openPdf }) => {
        if (host.contains(message)) pdf = openPdf(host, blob, message, position);
      }).catch(() => { message.textContent = "Could not load the PDF viewer."; });
      return;
    }

    const reader = new FileReader();
    cancel = () => reader.abort();
    reader.onerror = () => notice("Could not read the file.");
    if (top) reader.onloadend = () => host.scrollTo(0, top);
    reader.onload = () => {
      const image = /\.(png|jpe?g|webp)$/i.exec(name);
      if (image) return showImage(name, image[1].toLowerCase(), blob, reader.result);
      const tabular = /\.(csv|tsv)$/i.test(name);
      let assumedEncoding = false;
      let text;
      try {
        // A capped prefix can end in the middle of a UTF-8 character.
        text = new TextDecoder("utf-8", { fatal: true }).decode(reader.result, { stream: truncated });
      } catch {
        if (!tabular) return unsupported();
        text = new TextDecoder("windows-1252").decode(reader.result);
        assumedEncoding = true;
      }
      if (/[\x00-\x08\x0b\x0e-\x1a\x1c-\x1f]/.test(text)) return unsupported();
      if (assumedEncoding) notice("Assuming Windows-1252 for this preview.");
      if (truncated) notice(`Preview limited to the first ${textLimit / 1024} KiB.`);
      try {
        if (tabular) {
          const delimiter = /\.tsv$/i.test(name) ? "\t" : csvDelimiter(text);
          return show("Table", tablePreview(text, delimiter, truncated, notice), text);
        }
        if (!truncated && /\.json$/i.test(name)) return show("Formatted", formattedJson(text), text);
        if (!truncated && htmlPreviewOrigin && /\.html?$/i.test(name)) {
          const raw = source(text);
          host.append(raw);
          import("./html.js").then(async ({ supportsPreview, htmlControls }) => {
            if (await supportsPreview() && host.contains(raw)) {
              html = htmlControls(host, raw, controls, htmlPreviewOrigin);
            }
          }).catch(() => {}); // Keep the source available if browser checks fail.
          return;
        }
        if (!truncated && renderMarkdown && /\.(md|markdown)$/i.test(name)) {
          return show("Preview", renderMarkdown(text), text);
        }
      } catch {
        notice("Could not format this file. Showing the source.");
      }
      host.append(source(text));
    };
    reader.readAsArrayBuffer(blob.slice(0, textLimit));
  }

  // The host handles history when it leaves the viewer.
  return { open, clear, stopPreview: () => html?.stop("", false) };
}
