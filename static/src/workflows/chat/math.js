const DISPLAY_DELIMITERS = { "$$": "$$", "\\[": "\\]" };
const INLINE_DELIMITERS = { ...DISPLAY_DELIMITERS, "$": "$", "\\(": "\\)" };
const MAX_FORMULA_LENGTH = 4096;

function closingDelimiter(source, start, end, close) {
  for (let position = start; position < end;) {
    if (source.startsWith(close, position)) {
      if (close === "$" && source[position + 1] === "$") return -1;
      return position;
    }
    position += source[position] === "\\" ? 2 : 1;
  }
  return -1;
}

function mathInline(state, silent) {
  const { src, pos, posMax } = state;
  const pair = src.slice(pos, pos + 2);
  const open = Object.hasOwn(INLINE_DELIMITERS, pair) ? pair : src[pos];
  if (!Object.hasOwn(INLINE_DELIMITERS, open)) return false;
  if (open === "$" && src[pos - 1] === "$") return false;
  const close = INLINE_DELIMITERS[open];
  const start = pos + open.length;
  const newline = src.indexOf("\n", start);
  const limit = Math.min(posMax, start + MAX_FORMULA_LENGTH, newline < 0 ? posMax : newline);
  const end = closingDelimiter(src, start, limit, close);
  if (end <= start || end + close.length > posMax) return false;
  // Adjacent whitespace and a digit after a closing dollar are common in prices.
  if (open === "$" && (/\s/.test(src[start]) || /\s/.test(src[end - 1]) || /\d/.test(src[end + 1] ?? ""))) {
    return false;
  }
  if (!silent) {
    const token = state.push("chat_math", "", 0);
    token.content = src.slice(start, end);
    token.meta = { displayMode: Object.hasOwn(DISPLAY_DELIMITERS, open), source: src.slice(pos, end + close.length) };
  }
  state.pos = end + close.length;
  return true;
}

function mathBlock(state, first, last, silent) {
  const start = state.bMarks[first] + state.tShift[first];
  const open = state.src.slice(start, start + 2);
  if (!Object.hasOwn(DISPLAY_DELIMITERS, open) || state.sCount[first] - state.blkIndent >= 4) return false;

  const close = DISPLAY_DELIMITERS[open];
  const lines = [];
  for (let line = first; line < last; line += 1) {
    if (!state.isEmpty(line) && state.sCount[line] < state.blkIndent) return false;
    const from = state.bMarks[line] + state.tShift[line] + (line === first ? open.length : 0);
    const to = state.eMarks[line];
    if (to - start > MAX_FORMULA_LENGTH) return false;
    const text = state.src.slice(from, to);
    const end = closingDelimiter(text, 0, text.length, close);
    if (end < 0) {
      lines.push(text);
      continue;
    }
    if (text.slice(end + close.length).trim()) return false;
    lines.push(text.slice(0, end));
    const content = lines.join("\n");
    if (!content.trim()) return false;
    if (!silent) {
      const token = state.push("chat_math", "", 0);
      token.content = content;
      token.meta = { displayMode: true, source: open + content + close };
      token.map = [first, line + 1];
      state.line = line + 1;
    }
    return true;
  }
  return false;
}

export function addMathRules(markdown) {
  markdown.block.ruler.before("fence", "chat_math", mathBlock, { alt: ["paragraph"] });
  markdown.inline.ruler.before("escape", "chat_math", mathInline);
  markdown.renderer.rules.chat_math = (tokens, index, _options, environment) => {
    const position = environment.formulas.push(tokens[index]) - 1;
    return `<span data-chat-math="${position}"></span>`;
  };
}

export function renderMath(fragment, formulas) {
  for (const placeholder of fragment.querySelectorAll("span[data-chat-math]")) {
    const { content, meta: { displayMode, source } } = formulas[Number(placeholder.dataset.chatMath)];
    let html;
    try {
      html = window.katex.renderToString(content, { displayMode, trust: false, maxSize: 20 });
    } catch {
      placeholder.replaceWith(source);
      continue;
    }
    placeholder.replaceWith(window.DOMPurify.sanitize(html, {
      USE_PROFILES: { mathMl: true, svg: true },
      ADD_TAGS: ["span", "semantics", "annotation"],
      ADD_ATTR: ["encoding"],
      FORBID_TAGS: ["a", "image", "use"],
      FORBID_ATTR: ["href", "xlink:href", "src"],
      ALLOW_DATA_ATTR: false,
      RETURN_DOM_FRAGMENT: true,
    }));
  }
}
