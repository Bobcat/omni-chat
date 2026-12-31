// Check the full list, including Chromium's synthetic brand. Other products
// can advertise the same engine version alongside their own brand.
export function testedBuild(brands) {
  return brands?.length === 2 &&
    brands.some(b => b.brand === "Not/A)Brand" && b.version === "8.0.0.0") &&
    brands.some(b => b.brand === "Chromium" && ["159.0.8154.58", "159.0.8154.112"].includes(b.version));
}

export async function supportsPreview() {
  const agent = navigator.userAgentData;
  if (!agent || agent.mobile || agent.platform !== "Linux" || !window.navigation) return false;
  const { fullVersionList } = await agent.getHighEntropyValues(["fullVersionList"]);
  return testedBuild(fullVersionList);
}

export function htmlControls(host, raw, controls, origin) {
  let session, returning;
  const modes = controls("Source", "Preview", source => source ? stop() : start());
  const [source, preview] = modes.children;
  const restart = document.createElement("button");
  restart.type = "button";
  restart.textContent = "Restart";
  restart.hidden = true;
  restart.onclick = () => { if (session) load(); };
  modes.append(restart);
  const notice = document.createElement("div");
  notice.className = "file-viewer-notice";
  notice.role = "status";
  const warning = "Preview runs scripts. Network access is possible even when closing it. Avoid private files and personal details.";
  const historyFull = "Browser history is full. Open the chat in a new tab to preview this file.";
  notice.textContent = warning;
  host.prepend(modes, notice);

  function stop(message = "", restore = true) {
    if (!session) return returning;
    const { entry, key, controller } = session;
    session = null;
    controller.abort();
    raw.hidden = false;
    restart.hidden = true;
    source.setAttribute("aria-pressed", "true");
    preview.setAttribute("aria-pressed", "false");
    notice.textContent = message || warning;
    if (restore && navigation.currentEntry.key === key) {
      returning = navigation.traverseTo(entry).finished.catch(() => {
        notice.textContent = "Preview closed. Could not restore the previous history entry.";
      }).finally(() => { returning = null; });
      return returning;
    }
  }

  function start() {
    if (session) return;
    const entry = navigation.currentEntry?.key;
    // Leave room for the preview entry and one observable history change.
    const full = history.length >= 49;
    if (!full && !returning && !document.hidden && entry) {
      try {
        history.pushState({ ...history.state, htmlPreview: (history.state?.htmlPreview ?? 0) + 1 }, "");
      } catch {
        // A browser can refuse history changes. Leave the file inert.
      }
    }
    const key = navigation.currentEntry?.key;
    if (!key || entry === key) {
      source.setAttribute("aria-pressed", "true");
      preview.setAttribute("aria-pressed", "false");
      notice.textContent = full ? historyFull : "Could not start preview. Try opening the chat in a new tab.";
      return;
    }
    const count = history.length;
    const controller = new AbortController();
    session = { controller, entry, key };
    if (count >= 50) return stop(historyFull);
    const options = { signal: controller.signal };
    const check = () => {
      if (history.length !== count) stop("Preview closed because the page changed the browser history.");
    };
    const timer = setInterval(check, 25);
    controller.signal.onabort = () => clearInterval(timer);
    navigation.addEventListener("currententrychange", () => {
      if (navigation.currentEntry?.key !== key) stop("", false);
    }, options);
    addEventListener("popstate", () => stop("", false), options);
    addEventListener("pagehide", () => stop("", false), options);
    document.addEventListener("visibilitychange", () => {
      if (document.hidden) stop("Preview closed while this tab was hidden.");
      else check();
    }, options);
    raw.hidden = true;
    restart.hidden = false;
    host.scrollTo(0, 0);
    load();
  }

  function load() {
    session.load?.abort();
    const load = session.load = new AbortController();
    const signal = AbortSignal.any([session.controller.signal, load.signal]);
    const frame = document.createElement("iframe");
    frame.title = "HTML preview";
    frame.referrerPolicy = "no-referrer";
    frame.sandbox = "allow-scripts allow-same-origin";
    frame.src = origin + "/";
    notice.textContent = "Checking preview isolation…";
    const timeout = setTimeout(() => stop("Could not verify preview isolation. Showing source."), 6000);
    signal.onabort = () => {
      clearTimeout(timeout);
      frame.remove();
    };
    function ready(event) {
      if (event.origin !== origin || event.source !== frame.contentWindow || event.data !== "ready") return;
      removeEventListener("message", ready);
      clearTimeout(timeout);
      notice.textContent = warning;
      frame.contentWindow.postMessage({ html: raw.textContent }, origin);
    }
    addEventListener("message", ready, { signal });
    frame.addEventListener("load", () => frame.contentWindow.postMessage("check", origin), { signal, once: true });
    host.append(frame);
  }

  return { stop };
}
