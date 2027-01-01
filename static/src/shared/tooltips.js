export function mountTooltips() {
  const tip = document.createElement("div");
  tip.className = "hover-tip";
  tip.popover = "manual";
  tip.setAttribute("aria-hidden", "true");
  document.body.append(tip);
  let target, timer;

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
    target = event.target.closest("button[title], summary[title]");
    if (!target?.title) return;
    timer = setTimeout(() => {
      if (!target.matches(":hover") || !target.title) return;
      const box = target.getBoundingClientRect();
      const sidebar = target.dataset.updatedAt && target.closest(".sidebar");
      if (sidebar) {
        tip.dataset.date = new Date(target.dataset.updatedAt).toLocaleDateString(undefined, { dateStyle: "medium" });
      }
      tip.textContent = target.title;
      target.title = ""; // Suppress the browser's second, slower tooltip.
      tip.showPopover();
      if (sidebar) {
        const y = box.top + (box.height - tip.offsetHeight) / 2;
        tip.style.left = `${sidebar.getBoundingClientRect().right + 4}px`;
        tip.style.top = `${Math.max(6, Math.min(y, innerHeight - tip.offsetHeight - 6))}px`;
        return;
      }
      const x = box.left + (box.width - tip.offsetWidth) / 2;
      const y = box.bottom + 6 + tip.offsetHeight < innerHeight ? box.bottom + 6 : box.top - tip.offsetHeight - 6;
      tip.style.left = `${Math.max(6, Math.min(x, innerWidth - tip.offsetWidth - 6))}px`;
      tip.style.top = `${Math.max(6, y)}px`;
    }, 200);
  });
  document.addEventListener("pointerout", event => {
    if (target && !target.contains(event.relatedTarget)) hide();
  });
  document.addEventListener("scroll", event => {
    if (target && event.target.contains(target)) hide();
  }, true);
  for (const event of ["pointerdown", "keydown", "blur", "resize"]) window.addEventListener(event, hide);
}
