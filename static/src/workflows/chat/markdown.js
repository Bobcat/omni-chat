import { fileUrl } from "../../api-client.js";
import { addMathRules, renderMath } from "./math.js";

const CHAT_MARKDOWN_TAGS = [
  "a", "blockquote", "br", "code", "del", "em", "h1", "h2", "h3", "h4", "h5",
  "h6", "hr", "li", "ol", "p", "pre", "s", "span", "strong", "table", "tbody", "td",
  "th", "thead", "tr", "ul",
];
const CHAT_MARKDOWN_ATTRIBUTES = ["download", "href", "rel", "start", "target", "title"];

const markdown = window.markdownit({ breaks: true, html: false, linkify: true });
addMathRules(markdown);

markdown.inline.ruler.after("link", "citation", (state, silent) => {
  const { src, pos, posMax, env } = state;
  if (src[pos] !== "[" || silent || state.linkLevel || !env.sources?.size) return false;
  if (/[\p{L}\p{N}_]/u.test(src[pos - 1] ?? "")) return false;
  const match = /^\[([1-9]\d*)\]/.exec(src.slice(pos, posMax));
  if (!match) return false;
  const source = env.sources.get(Number(match[1]));
  if (!source) return false;
  const link = state.push("link_open", "a", 1);
  link.attrSet("href", source.url);
  link.attrSet("title", source.title);
  link.attrSet("data-citation", match[1]);
  state.push("text", "", 0).content = source.site;
  state.push("link_close", "a", -1);
  state.pos += match[0].length;
  return true;
});

function downloadParts(href) {
  const prefix = "attachment:/output/";
  if (document.body.dataset.files !== "1" || !href.startsWith(prefix)) return null;
  let parts;
  try {
    parts = href.slice(prefix.length).split("/").map(decodeURIComponent);
  } catch {
    return null;
  }
  const bytes = new TextEncoder();
  if (parts.length > 16 || bytes.encode("output/" + parts.join("/")).length > 1024) return null;
  for (const part of parts) {
    if (!part || part === "." || part === ".." || bytes.encode(part).length > 255
        || /[\/\\<>%#?|*\[\];\x60]|(?! )[\p{C}\p{Z}]/u.test(part)) return null;
  }
  return parts;
}

markdown.renderer.rules.link_open = (tokens, index, options, environment, renderer) => {
  const parts = downloadParts(tokens[index].attrGet("href"));
  if (parts && environment.downloads) {
    tokens[index].attrSet("href", "#");
    tokens[index].attrSet("data-download", String(environment.downloads.push(parts) - 1));
    return renderer.renderToken(tokens, index, options);
  }
  if (parts && environment.conversationId) {
    tokens[index].attrSet("href", fileUrl(environment.conversationId, "output", parts));
    tokens[index].attrSet("download", "");
  } else tokens[index].attrSet("target", "_blank");
  tokens[index].attrSet("rel", "noopener noreferrer");
  return renderer.renderToken(tokens, index, options);
};

function imageLabel(tokens, index, options, environment, renderer) {
  const label = renderer.renderInlineAsText(tokens[index].children, options, environment);
  return markdown.utils.escapeHtml(label || "Image");
}

markdown.renderer.rules.image = (tokens, index, options, environment, renderer) => {
  const label = imageLabel(tokens, index, options, environment, renderer);
  const precedingLink = tokens.slice(0, index).findLast(
    (token) => token.type === "link_open" || token.type === "link_close"
  );
  if (precedingLink?.type === "link_open") return label;
  const href = markdown.utils.escapeHtml(tokens[index].attrGet("src"));
  return `<a href="${href}" target="_blank" rel="noopener noreferrer">${label}</a>`;
};

const userCode = window.markdownit("zero").enable(["backticks", "fence"]);
// Keep indentation and empty lines in the text between fenced code blocks.
userCode.block.ruler.at("paragraph", (state, start, end) => {
  const [fence] = state.md.block.ruler.getRules("paragraph");
  let line = start + 1;
  while (line < end && !fence(state, line, end, true)) line++;
  state.push("paragraph_open", "p", 1);
  const text = state.push("inline", "", 0);
  text.content = state.src.slice(state.bMarks[start], state.eMarks[line - 1]);
  text.children = [];
  state.push("paragraph_close", "p", -1);
  state.line = line;
  return true;
});

export function renderUserCode(text) {
  return renderMarkdown(userCode, text, {});
}

const documentMarkdown = window.markdownit({ html: false });
addMathRules(documentMarkdown);
documentMarkdown.renderer.rules.link_open = documentMarkdown.renderer.rules.link_close = () => "";
documentMarkdown.renderer.rules.image = imageLabel;

export function renderDocumentMarkdown(text) {
  const article = document.createElement("article");
  article.className = "message-markdown";
  article.append(renderMarkdown(documentMarkdown, text, { formulas: [] }));
  return article;
}

function renderMarkdown(parser, text, environment) {
  const html = parser.render(text, environment);
  // Account for both the size of each formula and the cost of starting a KaTeX render.
  if (parser === documentMarkdown) {
    const cost = environment.formulas.reduce((sum, { content }) => sum + 32 + content.length, 0);
    if (cost > 32 * 1024) throw new RangeError();
  }
  const fragment = window.DOMPurify.sanitize(html, {
    ALLOWED_TAGS: CHAT_MARKDOWN_TAGS,
    ALLOWED_ATTR: [...CHAT_MARKDOWN_ATTRIBUTES, "data-chat-math", "data-download", "data-citation"],
    ALLOW_ARIA_ATTR: false,
    ALLOW_DATA_ATTR: false,
    RETURN_DOM_FRAGMENT: true,
  });
  renderMath(fragment, environment.formulas);
  return fragment;
}

export function renderAssistantMarkdown(text, conversationId, download, sources) {
  const environment = { formulas: [], conversationId, downloads: download ? [] : null, sources };
  const fragment = renderMarkdown(markdown, text, environment);
  if (download) {
    for (const link of fragment.querySelectorAll("a[data-download]")) {
      const parts = environment.downloads[link.dataset.download];
      link.removeAttribute("data-download");
      link.addEventListener("click", (event) => {
        event.preventDefault();
        download(parts);
      });
    }
  }
  return fragment;
}
