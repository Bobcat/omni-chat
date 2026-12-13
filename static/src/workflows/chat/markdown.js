import { addMathRules, renderMath } from "./math.js";

const CHAT_MARKDOWN_TAGS = [
  "a", "blockquote", "br", "code", "del", "em", "h1", "h2", "h3", "h4", "h5",
  "h6", "hr", "li", "ol", "p", "pre", "s", "span", "strong", "table", "tbody", "td",
  "th", "thead", "tr", "ul",
];
const CHAT_MARKDOWN_ATTRIBUTES = ["href", "rel", "start", "target", "title"];

const markdown = window.markdownit({ breaks: true, html: false, linkify: true });
addMathRules(markdown);

markdown.renderer.rules.link_open = (tokens, index, options, environment, renderer) => {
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

export function renderAssistantMarkdown(text, { allowLinks = true } = {}) {
  const environment = { formulas: [] };
  const fragment = window.DOMPurify.sanitize(markdown.render(text, environment), {
    ALLOWED_TAGS: CHAT_MARKDOWN_TAGS,
    ALLOWED_ATTR: [...(allowLinks ? CHAT_MARKDOWN_ATTRIBUTES : ["start"]), "data-chat-math"],
    FORBID_TAGS: allowLinks ? [] : ["a"],
    ALLOW_ARIA_ATTR: false,
    ALLOW_DATA_ATTR: false,
    RETURN_DOM_FRAGMENT: true,
  });
  renderMath(fragment, environment.formulas);
  return fragment;
}
