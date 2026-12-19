import {
  bindMobileSidebarDismiss,
  createShellPersistence,
  ShellState,
} from "../foundation/spa-foundation/index.js";
import { mountChat } from "./workflows/chat/index.js";
import { mountChatHistory } from "./workflows/chat/history.js";
import { mountSettings } from "./workflows/settings/index.js";

const viewport = window.visualViewport;
if (viewport) {
  const root = document.documentElement;
  const updateViewport = () => {
    if (viewport.scale === 1) {
      root.style.setProperty("--viewport-height", `${viewport.height}px`);
      root.style.setProperty("--viewport-top", `${viewport.offsetTop}px`);
    } else {
      root.style.removeProperty("--viewport-height");
      root.style.removeProperty("--viewport-top");
    }
  };
  viewport.addEventListener("resize", updateViewport);
  viewport.addEventListener("scroll", updateViewport);
  updateViewport();
}

const chat = document.querySelector("#chat");
const { newConversation, restoreConversation, stopListening } = mountChat(chat, (id, options) => history.refresh(id, options));
const sidebar = document.querySelector("#sidebar");
const sidebarToggle = document.querySelector("#sidebar-toggle");
const sidebarContent = document.querySelector("#sidebar-content");
const mobile = matchMedia("(max-width: 600px)");
const settingsButton = document.querySelector("#open-settings");
const settings = mountSettings(mobile, (open, inSheet) => {
  if (open) stopListening();
  chat.hidden = open && !inSheet;
  if (open) settingsButton.setAttribute("aria-current", "page");
  else settingsButton.removeAttribute("aria-current");
});
const shellState = new ShellState();
const persistence = createShellPersistence({
  storageKey: "omni-chat.shell",
  shellState,
  getPreset: () => "modern",
  getRoundedSidebar: () => false,
});
const history = mountChatHistory(document.querySelector("#chat-history"), {
  selectChat: settings.close,
  openChat: (saved) => {
    if (mobile.matches) shellState.setSidebarOpen(false, "openConversation");
    restoreConversation(saved);
  },
  newChat: newConversation,
});

function renderSidebar(open) {
  const restoreFocus = mobile.matches && !open && sidebarContent.contains(document.activeElement);
  const label = open ? "Collapse sidebar" : "Expand sidebar";
  sidebar.classList.toggle("expanded", open);
  sidebarToggle.setAttribute("aria-expanded", String(open));
  sidebarToggle.setAttribute("aria-label", label);
  sidebarToggle.title = label;
  chat.inert = mobile.matches && open;
  if (restoreFocus) sidebarToggle.focus();
}

function restoreSidebar() {
  const open = !mobile.matches && persistence.resolve({ sidebarOpen: true }).sidebarOpen;
  if (!shellState.setSidebarOpen(open, "viewport")) renderSidebar(open);
}

shellState.subscribe(({ next, reason }) => {
  renderSidebar(next.sidebarOpen);
  if (!mobile.matches && reason === "toggleSidebar") persistence.save();
});
bindMobileSidebarDismiss(shellState, sidebar);
sidebarToggle.addEventListener("click", () => shellState.toggleSidebar());
if (document.body.dataset.publicChat === "1") {
  const notice = document.querySelector("#privacy-notice");
  const dismiss = document.querySelector("#privacy-dismiss");
  const storageKey = "omni-chat.hide-privacy-notice";
  let dismissed = false;
  try {
    dismissed = localStorage.getItem(storageKey) === "1";
  } catch {
    // The notice is still usable in browsers that block storage.
  }
  document.querySelector("#privacy-nav").hidden = false;
  document.querySelector("#open-privacy").addEventListener("click", () => {
    if (mobile.matches) shellState.setSidebarOpen(false, "openPrivacy");
    dismiss.checked = dismissed;
    notice.showModal();
  });
  document.querySelector("#privacy-continue").addEventListener("click", () => {
    dismissed = dismiss.checked;
    try {
      if (dismissed) localStorage.setItem(storageKey, "1");
      else localStorage.removeItem(storageKey);
    } catch {
      // The preference applies for this page even when it cannot be saved.
    }
    notice.close();
  });
  if (!dismissed) notice.showModal();
}
settingsButton.addEventListener("click", () => {
  if (mobile.matches) shellState.setSidebarOpen(false, "openSettings");
  settings.open();
});
document.addEventListener("keydown", (event) => {
  if (event.key === "Escape" && mobile.matches && shellState.getSnapshot().sidebarOpen) {
    shellState.setSidebarOpen(false, "escape");
  }
});
document.querySelector("#new-chat").addEventListener("click", () => {
  history.cancelOpen();
  settings.close();
  if (mobile.matches) shellState.setSidebarOpen(false, "newConversation");
  newConversation();
});
mobile.addEventListener("change", restoreSidebar);
restoreSidebar();
history.refresh();
