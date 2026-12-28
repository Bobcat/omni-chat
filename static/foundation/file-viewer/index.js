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

export function createFileViewer(host, { renderMarkdown } = {}) {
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

  function show(label, preview, text) {
    const modes = document.createElement("div");
    modes.className = "file-modes";
    const raw = source(text);
    raw.hidden = true;
    for (const name of [label, "Source"]) {
      const button = document.createElement("button");
      button.type = "button";
      button.textContent = name;
      button.setAttribute("aria-pressed", String(name === label));
      button.onclick = () => {
        for (const item of modes.children) item.setAttribute("aria-pressed", String(item === button));
        preview.hidden = name === "Source";
        raw.hidden = !preview.hidden;
        host.scrollTo(0, 0);
      };
      modes.append(button);
    }
    host.append(modes, preview, raw);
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
      try {
        if (/\.(csv|tsv)$/i.test(name)) {
          const delimiter = /\.tsv$/i.test(name) ? "\t" : csvDelimiter(text);
          return show("Table", tablePreview(text, delimiter, truncated, notice), text);
        }
        if (!truncated && /\.json$/i.test(name)) return show("Formatted", formattedJson(text), text);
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

  return { open, clear };
}
