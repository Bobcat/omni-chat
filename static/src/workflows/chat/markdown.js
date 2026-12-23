import { outputDownloadUrl } from "../../api-client.js";
import { addMathRules, renderMath } from "./math.js";

const CHAT_MARKDOWN_TAGS = [
  "a", "blockquote", "br", "code", "del", "em", "h1", "h2", "h3", "h4", "h5",
  "h6", "hr", "li", "ol", "p", "pre", "s", "span", "strong", "table", "tbody", "td",
  "th", "thead", "tr", "ul",
];
const CHAT_MARKDOWN_ATTRIBUTES = ["href", "rel", "start", "target", "title"];

const markdown = window.markdownit({ breaks: true, html: false, linkify: true });
addMathRules(markdown);

function downloadUrl(href, conversationId) {
  const prefix = "attachment:/output/";
  if (!conversationId || document.body.dataset.downloads !== "1" || !href.startsWith(prefix)) return null;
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
  return outputDownloadUrl(conversationId, parts);
}

markdown.renderer.rules.link_open = (tokens, index, options, environment, renderer) => {
  const download = downloadUrl(tokens[index].attrGet("href"), environment.conversationId);
  if (download) tokens[index].attrSet("href", download);
  tokens[index].attrSet("target", "_blank");
  tokens[index].attrSet("rel", "noopener noreferrer");
  return renderer.renderToken(tokens, index, options);
};

markdown.renderer.rules.image = (tokens, index, options, environment, renderer) => {
  const image = tokens[index];
  const { escapeHtml } = markdown.utils;
  const label = escapeHtml(renderer.renderInlineAsText(image.children, options, environment) || "Image");
  const precedingLink = tokens.slice(0, index).findLast(
    (token) => token.type === "link_open" || token.type === "link_close"
  );
  if (precedingLink?.type === "link_open") return label;
  const href = escapeHtml(image.attrGet("src"));
  return `<a href="${href}" target="_blank" rel="noopener noreferrer">${label}</a>`;
};

export function renderAssistantMarkdown(text, conversationId) {
  const environment = { formulas: [], conversationId };
  const fragment = window.DOMPurify.sanitize(markdown.render(text, environment), {
    ALLOWED_TAGS: CHAT_MARKDOWN_TAGS,
    ALLOWED_ATTR: [...CHAT_MARKDOWN_ATTRIBUTES, "data-chat-math"],
    ALLOW_ARIA_ATTR: false,
    ALLOW_DATA_ATTR: false,
    RETURN_DOM_FRAGMENT: true,
  });
  renderMath(fragment, environment.formulas);
  return fragment;
}
