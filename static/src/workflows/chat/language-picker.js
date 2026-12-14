const LANGUAGE_KEY = "omni-chat.voice-language";
const RECENT_KEY = "omni-chat.recent-voice-languages";
const RECENT_LIMIT = 4;
const POPOVER_WIDTH = 440;
const POPOVER_MAX_HEIGHT = 640;
const POPOVER_MARGIN = 16;
const ANCHOR_GAP = 6;
const LANGUAGES = new Map([
  ["auto", "Auto detect"], ["af", "Afrikaans"], ["ar", "Arabic"], ["bn", "Bengali"],
  ["bg", "Bulgarian"], ["zh", "Chinese"], ["hr", "Croatian"], ["cs", "Czech"],
  ["da", "Danish"], ["nl", "Dutch"], ["en", "English"], ["fi", "Finnish"],
  ["fr", "French"], ["de", "German"], ["el", "Greek"], ["he", "Hebrew"],
  ["hi", "Hindi"], ["hu", "Hungarian"], ["id", "Indonesian"], ["it", "Italian"],
  ["ja", "Japanese"], ["ko", "Korean"], ["ms", "Malay"], ["no", "Norwegian"],
  ["fa", "Persian"], ["pl", "Polish"], ["pt", "Portuguese"], ["ro", "Romanian"],
  ["ru", "Russian"], ["sk", "Slovak"], ["es", "Spanish"], ["sw", "Swahili"],
  ["sv", "Swedish"], ["tl", "Tagalog"], ["ta", "Tamil"], ["th", "Thai"],
  ["tr", "Turkish"], ["uk", "Ukrainian"], ["ur", "Urdu"], ["vi", "Vietnamese"],
]);

function initialLanguage() {
  try {
    const saved = localStorage.getItem(LANGUAGE_KEY);
    if (LANGUAGES.has(saved)) return saved;
  } catch {
    // Keep language selection available when browser storage is disabled.
  }
  const preferred = navigator.languages?.length ? navigator.languages : [navigator.language];
  for (const locale of preferred) {
    const code = locale?.toLowerCase().split("-")[0];
    const language = code === "nb" ? "no" : code;
    if (LANGUAGES.has(language)) return language;
  }
  return "auto";
}

export function languagePicker(form, onSelect) {
  const trigger = form.querySelector("#voice-language");
  const label = trigger.querySelector(".voice-language-label");
  const dialog = form.querySelector("#language-menu");
  const closeButton = dialog.querySelector(".picker-close");
  const search = dialog.querySelector("input");
  const list = dialog.querySelector(".language-options");
  const mobile = matchMedia("(max-width: 600px), (pointer: coarse)");
  const viewport = window.visualViewport;
  let language = initialLanguage();
  let recent = [];
  try {
    const saved = JSON.parse(localStorage.getItem(RECENT_KEY) ?? "[]");
    if (Array.isArray(saved)) {
      recent = [...new Set(saved.filter((code) => code !== "auto" && LANGUAGES.has(code)))].slice(0, RECENT_LIMIT);
    }
  } catch {
    // Recent choices still work for this page.
  }

  function updateLabel() {
    label.textContent = language === "auto" ? "Auto" : language.toUpperCase();
    trigger.title = `Spoken language: ${LANGUAGES.get(language)}`;
    trigger.setAttribute("aria-label", trigger.title);
  }

  function close(restoreFocus = true) {
    if (!dialog.open) return;
    dialog.close();
    trigger.setAttribute("aria-expanded", "false");
    if (restoreFocus) trigger.focus({ preventScroll: true });
  }

  function select(code) {
    language = code;
    if (code !== "auto") recent = [code, ...recent.filter((item) => item !== code)].slice(0, RECENT_LIMIT);
    try {
      localStorage.setItem(LANGUAGE_KEY, code);
      localStorage.setItem(RECENT_KEY, JSON.stringify(recent));
    } catch {
      // Keep the choice for this page when browser storage is unavailable.
    }
    updateLabel();
    close();
    onSelect(code);
  }

  function row(code, name) {
    const button = document.createElement("button");
    button.className = "language-option";
    button.type = "button";
    button.textContent = name;
    button.setAttribute("aria-pressed", String(code === language));
    if (code === language) {
      const check = document.createElement("span");
      check.textContent = "✓";
      check.setAttribute("aria-hidden", "true");
      button.append(check);
    }
    button.addEventListener("click", () => select(code));
    return button;
  }

  function heading(name) {
    const title = document.createElement("h3");
    title.textContent = name;
    return title;
  }

  function render() {
    const query = search.value.trim().toLowerCase();
    const matching = [...LANGUAGES].filter(([code, name]) =>
      code === query || name.toLowerCase().includes(query));
    list.replaceChildren();
    if (!matching.length) {
      const empty = document.createElement("p");
      empty.className = "language-empty";
      empty.textContent = "No languages found";
      list.append(empty);
    } else if (query) {
      list.append(...matching.map(([code, name]) => row(code, name)));
    } else {
      list.append(row("auto", LANGUAGES.get("auto")));
      if (recent.length) {
        list.append(heading("Recent"), ...recent.map((code) => row(code, LANGUAGES.get(code))));
      }
      let letter = "";
      for (const [code, name] of matching) {
        if (code === "auto") continue;
        if (name[0] !== letter) {
          letter = name[0];
          list.append(heading(letter));
        }
        list.append(row(code, name));
      }
    }
    list.scrollTop = 0;
  }

  function fitViewport() {
    if (!dialog.open) return;
    const height = viewport?.height ?? window.innerHeight;
    const top = viewport?.offsetTop ?? 0;
    if (mobile.matches) {
      const bottom = Math.max(0, window.innerHeight - height - top);
      dialog.style.setProperty("--language-sheet-bottom", `${bottom}px`);
      dialog.style.setProperty("--language-sheet-height", `${height}px`);
      return;
    }

    const left = viewport?.offsetLeft ?? 0;
    const width = viewport?.width ?? window.innerWidth;
    const anchor = trigger.getBoundingClientRect();
    const panelWidth = Math.min(POPOVER_WIDTH, width - POPOVER_MARGIN * 2);
    const panelLeft = Math.min(Math.max(anchor.left, left + POPOVER_MARGIN),
      left + width - panelWidth - POPOVER_MARGIN);
    const maxHeight = Math.min(POPOVER_MAX_HEIGHT, height * 0.78);
    const above = anchor.top - top - ANCHOR_GAP - POPOVER_MARGIN;
    const below = top + height - anchor.bottom - ANCHOR_GAP - POPOVER_MARGIN;
    const opensAbove = below < maxHeight && above > below;
    dialog.style.setProperty("--language-popover-left", `${panelLeft}px`);
    dialog.style.setProperty("--language-popover-width", `${panelWidth}px`);
    dialog.style.setProperty("--language-popover-height", `${Math.min(maxHeight, opensAbove ? above : below)}px`);
    dialog.style.setProperty("--language-popover-top", opensAbove ? "auto" : `${anchor.bottom + ANCHOR_GAP}px`);
    dialog.style.setProperty("--language-popover-bottom",
      opensAbove ? `${window.innerHeight - anchor.top + ANCHOR_GAP}px` : "auto");
  }

  trigger.addEventListener("click", () => {
    search.value = "";
    render();
    dialog.showModal();
    fitViewport();
    trigger.setAttribute("aria-expanded", "true");
    (mobile.matches ? closeButton : search).focus({ preventScroll: true });
  });
  closeButton.addEventListener("click", () => close());
  dialog.addEventListener("cancel", (event) => {
    event.preventDefault();
    close();
  });
  dialog.addEventListener("click", (event) => {
    if (event.target !== dialog) return;
    const rect = dialog.getBoundingClientRect();
    if (event.clientX < rect.left || event.clientX > rect.right
        || event.clientY < rect.top || event.clientY > rect.bottom) close();
  });
  search.addEventListener("input", render);
  search.addEventListener("keydown", (event) => {
    if (event.key !== "Enter") return;
    event.preventDefault();
    const matches = list.querySelectorAll("button");
    if (matches.length === 1) matches[0].click();
  });
  viewport?.addEventListener("resize", fitViewport);
  viewport?.addEventListener("scroll", fitViewport);
  window.addEventListener("resize", fitViewport);
  updateLabel();

  return {
    get value() { return language; },
    setAvailability({ hidden, disabled }) {
      trigger.hidden = hidden;
      trigger.disabled = disabled;
      if (hidden || disabled) close(false);
      else fitViewport();
    },
  };
}
