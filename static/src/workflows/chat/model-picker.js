const REASONING_LABELS = new Map([
  ["none", "Off"], ["disabled", "Off"], ["enabled", "On"], ["minimal", "Minimal"],
  ["low", "Low"], ["medium", "Medium"], ["high", "High"], ["xhigh", "Extra high"], ["max", "Max"],
]);

export const modelLabel = (name, display) => display[name]?.display_name || name;
export const reasoningLabel = value => REASONING_LABELS.get(value) ?? value;

export function modelPicker(form, onSelectModel) {
  const trigger = form.querySelector("#chat-model");
  const label = trigger.querySelector(".model-label");
  const menu = form.querySelector("#model-menu");
  const options = menu.querySelector(".model-menu-options");
  options.tabIndex = -1;
  const notice = menu.querySelector(".model-menu-status");
  const closeButton = menu.querySelector(".picker-close");
  const mobile = matchMedia("(max-width: 600px), (pointer: coarse)");
  let current;
  let effort = "";
  let field;
  let state;

  function close(restoreFocus = true) {
    if (!menu.open) return;
    menu.close();
    trigger.setAttribute("aria-expanded", "false");
    if (restoreFocus) trigger.focus({ preventScroll: true });
  }

  trigger.addEventListener("click", () => {
    if (menu.open) {
      close();
      return;
    }
    if (mobile.matches) {
      options.scrollTop = 0;
      menu.showModal();
    } else {
      menu.show();
    }
    trigger.setAttribute("aria-expanded", "true");
    const first = mobile.matches ? closeButton
      : options.querySelector('button[aria-pressed="true"]:enabled') ?? options.querySelector("button:enabled");
    (first ?? options).focus({ preventScroll: true });
  });
  closeButton.addEventListener("click", () => close());
  menu.addEventListener("cancel", (event) => {
    event.preventDefault();
    close();
  });
  menu.addEventListener("keydown", (event) => {
    if (event.key === "Escape") {
      event.preventDefault();
      close();
    }
  });
  document.addEventListener("pointerdown", (event) => {
    if (!menu.open || trigger.contains(event.target)) return;
    if (event.target === menu) {
      const rect = menu.getBoundingClientRect();
      if (event.clientX < rect.left || event.clientX > rect.right
          || event.clientY < rect.top || event.clientY > rect.bottom) close();
    } else if (!menu.contains(event.target)) {
      close(false);
    }
  });
  document.addEventListener("focusin", (event) => {
    if (!mobile.matches && menu.open && !menu.contains(event.target) && !trigger.contains(event.target)) close(false);
  });
  mobile.addEventListener("change", () => close());

  function row(key, text, checked, onClick, { locked = false, description } = {}) {
    const item = document.createElement("button");
    item.type = "button";
    item.className = "model-menu-option";
    item.dataset.option = key;
    item.disabled = !onClick;
    if (state.busy) item.setAttribute("aria-disabled", "true");
    if (checked !== null) item.setAttribute("aria-pressed", String(checked));
    const body = document.createElement("span");
    const title = document.createElement("span");
    title.textContent = text;
    if (locked) {
      const lock = document.createElement("small");
      lock.textContent = " (locked)";
      title.append(lock);
    }
    body.append(title);
    if (description) {
      const subtitle = document.createElement("span");
      subtitle.className = "model-menu-description";
      subtitle.textContent = description;
      body.append(subtitle);
    }
    item.append(body);
    if (checked) {
      const check = document.createElement("span");
      check.textContent = "✓";
      check.setAttribute("aria-hidden", "true");
      item.append(check);
    }
    item.addEventListener("click", () => {
      if (state.busy || !onClick) return;
      close();
      onClick();
    });
    return item;
  }

  function group(title) {
    const section = document.createElement("section");
    if (title) {
      const heading = document.createElement("h3");
      heading.textContent = title;
      section.append(heading);
    }
    options.append(section);
    return section;
  }

  function render(next) {
    const focused = options.contains(document.activeElement) ? document.activeElement.dataset.option : undefined;
    if (next.current !== current) effort = "";
    ({ current } = next);
    state = next;
    notice.textContent = state.notice;
    notice.classList.toggle("error", state.error);
    const controls = state.controls[current];
    const efforts = controls?.reasoning_efforts ?? [];
    field = efforts.length ? "reasoning_effort" : "thinking";
    const values = efforts.length ? efforts : (controls?.thinking_modes ?? []).filter((mode) => mode !== "default");
    if (!values.includes(effort)) {
      effort = values.includes(controls?.reasoning_default) ? controls.reasoning_default : values[0];
    }
    const effortLabel = reasoningLabel(effort);
    const name = current ? modelLabel(current, state.display) : "Model";
    label.textContent = current && !state.loaded.includes(current) ? `${name} (unavailable)`
      : values.length ? `${name} · ${effortLabel}` : name;
    trigger.title = label.textContent;

    options.replaceChildren();
    const loadedGroup = group();
    for (const model of state.loaded) {
      const selected = model === current;
      const choose = () => onSelectModel(model, false);
      loadedGroup.append(row(`model:${model}`, modelLabel(model, state.display), selected, choose, {
        locked: model === state.locked,
        description: state.display[model]?.short_description,
      }));
    }
    if (values.length) {
      const effortGroup = group(efforts.length ? "Reasoning effort" : "Thinking");
      for (const value of values) {
        const label = reasoningLabel(value);
        effortGroup.append(row(`effort:${value}`, label, value === effort, () => {
          effort = value;
          render(state);
        }));
      }
    }
    if (state.unloaded.length) {
      const unloadedGroup = group("Not loaded");
      for (const model of state.unloaded) {
        const choose = state.loadable.includes(model) ? () => onSelectModel(model, true) : null;
        unloadedGroup.append(row(`model:${model}`, modelLabel(model, state.display), null, choose, {
          description: state.display[model]?.short_description,
        }));
      }
    }
    if (focused !== undefined && menu.open) {
      const buttons = Array.from(options.querySelectorAll("button:enabled"));
      const target = buttons.find((button) => button.dataset.option === focused)
        ?? options.querySelector('[aria-pressed="true"]') ?? buttons[0];
      (target ?? options).focus({ preventScroll: true });
    }
  }

  return {
    render,
    close,
    setDisabled(disabled) {
      if (disabled) close();
      trigger.disabled = disabled;
    },
    replyControls: () => effort ? { [field]: effort } : {},
  };
}
