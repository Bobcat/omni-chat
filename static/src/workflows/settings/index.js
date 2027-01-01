const SETTINGS = "#settings";
const APPEARANCE = "#settings/appearance";
const NEW_CHATS = "#settings/new-chats";

export function mountSettings(mobile, chatSettings, onNavigate) {
  const page = document.querySelector("#settings-page");
  const sheet = document.querySelector("#settings-sheet");
  const body = sheet.querySelector(".settings-sheet-body");
  const title = document.querySelector("#settings-sheet-title");
  const back = document.querySelector("#settings-back");
  const openAppearance = document.querySelector("#open-appearance");
  const openNewChats = document.querySelector("#open-new-chats");
  const newChats = document.querySelector("#new-chats-options");
  const appearance = document.querySelector("#appearance-options");
  const heading = document.querySelector("#appearance-title");
  let previousView = "";
  let backPending;

  function render() {
    const hash = window.location.hash;
    const open = hash === SETTINGS || hash === APPEARANCE || (chatSettings !== null && hash === NEW_CHATS);
    const onMobile = open && mobile.matches;
    const nested = onMobile && hash !== SETTINGS;
    const view = onMobile ? hash : open ? "desktop" : "";
    const viewChanged = previousView !== view;
    previousView = view;
    page.hidden = !open || onMobile;
    if (viewChanged) onNavigate(open, onMobile);

    const parent = onMobile ? body : page;
    if (appearance.parentElement !== parent) parent.append(appearance, newChats);
    appearance.hidden = onMobile && hash !== APPEARANCE;
    newChats.hidden = !chatSettings || (onMobile && hash !== NEW_CHATS);
    if (viewChanged && open && !newChats.hidden) chatSettings.reset();
    if (onMobile) {
      title.textContent = !nested ? "Settings" : hash === APPEARANCE ? "Appearance" : "New chats";
      back.setAttribute("aria-label", nested ? "Back to settings" : "Close settings");
      sheet.toggleAttribute("data-nested", nested);
      openAppearance.hidden = nested;
      openNewChats.hidden = !chatSettings || nested;
      if (!sheet.open) sheet.showModal();
      if (viewChanged) back.focus();
    } else {
      if (sheet.open) sheet.close();
      if (open && viewChanged) heading.focus();
    }
  }

  function navigate(hash) {
    if (window.location.hash === hash || backPending) return;
    if (hash !== SETTINGS && !window.history.state?.settingsDepth) {
      // Establish a chat entry when Settings was opened from a direct link.
      window.history.replaceState(null, "", window.location.pathname + window.location.search);
      window.history.pushState({ settingsDepth: 1 }, "", SETTINGS);
    }
    window.history.pushState({ settingsDepth: hash === SETTINGS ? 1 : 2 }, "", hash);
    render();
  }

  function close(all = false) {
    if (!previousView || backPending) return backPending;
    const depth = window.history.state?.settingsDepth ?? 0;
    if (depth) {
      backPending = new Promise(resolve => window.addEventListener("popstate", () => resolve(), { once: true }));
      window.history.go(all ? -depth : -1);
      return backPending;
    } else {
      // A direct link has no settings entry to go back to.
      const next = !all && window.location.hash !== SETTINGS
        ? SETTINGS : window.location.pathname + window.location.search;
      window.history.replaceState(null, "", next);
      render();
    }
  }

  back.addEventListener("click", () => close());
  openNewChats.addEventListener("click", () => navigate(NEW_CHATS));
  openAppearance.addEventListener("click", () => navigate(APPEARANCE));
  sheet.addEventListener("cancel", (event) => {
    event.preventDefault();
    close(true);
  });
  sheet.addEventListener("click", (event) => {
    if (event.target === sheet && event.clientY < sheet.getBoundingClientRect().top) close(true);
  });
  window.addEventListener("popstate", () => {
    backPending = null;
    render();
  });
  window.addEventListener("hashchange", render);
  mobile.addEventListener("change", render);
  render();
  return {
    open: () => { if (!previousView) navigate(SETTINGS); },
    close: () => close(true),
  };
}
