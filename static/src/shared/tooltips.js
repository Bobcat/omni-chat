export function mountTooltips() {
  const tip = document.createElement("div");
  tip.className = "hover-tip";
  tip.popover = "manual";
  tip.setAttribute("aria-hidden", "true");
  document.body.append(tip);
  let target, timer, click;

  function hide() {
    clearTimeout(timer);
    if (tip.matches(":popover-open")) {
      tip.hidePopover();
      delete tip.dataset.date;
      if (!target.title) target.title = tip.textContent;
    }
    target = null;
  }

  document.addEventListener("pointerover", event => {
    if (event.pointerType !== "mouse" || target?.contains(event.target)) return;
    hide();
    if (click?.x === event.clientX && click.y === event.clientY) return;
    click = null;
    target = event.target.closest("button[title], summary[title]");
    if (!target?.title) return;
    timer = setTimeout(() => {
      if (!target.matches(":hover") || !target.title) return;
      if (target.dataset.updatedAt) {
        tip.dataset.date = new Date(target.dataset.updatedAt).toLocaleDateString(undefined, { dateStyle: "medium" });
      }
      tip.textContent = target.title;
      target.title = ""; // Suppress the browser's second, slower tooltip.
      tip.showPopover({ source: target.dataset.updatedAt ? target.closest("li") : target });
    }, 200);
  });
  document.addEventListener("pointerout", event => {
    if (target && !target.contains(event.relatedTarget)) hide();
  });
  document.addEventListener("scroll", event => {
    if (target && event.target.contains(target)) hide();
  }, true);
  window.addEventListener("pointerdown", event => {
    click = { x: event.clientX, y: event.clientY };
    hide();
  });
  for (const event of ["keydown", "blur", "resize"]) window.addEventListener(event, hide);
}
