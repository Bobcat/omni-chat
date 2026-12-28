import { getDocument, PDFWorker, TextLayer } from "./vendor/pdfjs/6.3.289/legacy/build/pdf.min.mjs";

const root = new URL("./vendor/pdfjs/6.3.289/", import.meta.url);
const pdfToCss = 96 / 72;
const pixelLimit = 4096 * 4096;
const maxSide = 8192;

// Same fractional DPR rounding as Omni Translate's PDF viewer.
function approximateFraction(value) {
  if (Math.floor(value) === value) return [value, 1];
  const inverse = 1 / value;
  const limit = 8;
  if (inverse > limit) return [1, limit];
  if (Math.floor(inverse) === inverse) return [1, inverse];

  const target = value > 1 ? inverse : value;
  let lowerNumerator = 0;
  let lowerDenominator = 1;
  let upperNumerator = 1;
  let upperDenominator = 1;
  while (true) {
    const numerator = lowerNumerator + upperNumerator;
    const denominator = lowerDenominator + upperDenominator;
    if (denominator > limit) break;
    if (target <= numerator / denominator) {
      upperNumerator = numerator;
      upperDenominator = denominator;
    } else {
      lowerNumerator = numerator;
      lowerDenominator = denominator;
    }
  }
  const useLower = target - (lowerNumerator / lowerDenominator)
    < (upperNumerator / upperDenominator) - target;
  const numerator = useLower ? lowerNumerator : upperNumerator;
  const denominator = useLower ? lowerDenominator : upperDenominator;
  return target === value ? [numerator, denominator] : [denominator, numerator];
}

function canvasSize({ width, height }) {
  const scale = Math.min(window.devicePixelRatio || 1, Math.sqrt(pixelLimit / (width * height)),
    maxSide / Math.max(width, height));
  const [pixels, css] = approximateFraction(scale);
  const round = (length, step) => Math.max(1, Math.floor(length / step)) * step;
  const w = round(width * scale, pixels);
  const h = round(height * scale, pixels);
  const cssWidth = round(width, css);
  const cssHeight = round(height, css);
  return { w, h, cssWidth, cssHeight, step: css, transform: [w / cssWidth, 0, 0, h / cssHeight, 0, 0] };
}

export function openPdf(host, blob, message) {
  const reader = new FileReader();
  const bar = document.createElement("div");
  bar.className = "pdf-toolbar";
  bar.innerHTML = `
    <button type="button" aria-label="Previous page" title="Previous page">‹</button>
    <input aria-label="Page number" inputmode="numeric" autocomplete="off">
    <span></span>
    <button type="button" aria-label="Next page" title="Next page">›</button>
    <button type="button" aria-label="Zoom out" title="Zoom out">−</button>
    <output></output>
    <button type="button" aria-label="Zoom in" title="Zoom in">+</button>
    <button type="button" aria-label="Fit width" title="Fit width">↔</button>`;
  const [previous, number, total, next, minus, zoom, plus, fit] = bar.children;
  const scroll = document.createElement("div");
  scroll.className = "pdf-scroll";
  scroll.tabIndex = 0;
  scroll.setAttribute("role", "region");
  scroll.setAttribute("aria-label", "PDF pages");
  const stack = document.createElement("div");
  stack.className = "pdf-stack";
  scroll.append(stack);

  const tabIndex = host.getAttribute("tabindex");
  const active = new Set();
  let pages = [];
  let port, worker, task, doc, timer, resolution;
  let painting = 0;
  let anchor = null;
  let placed = 0;
  let closed = false;
  let current = 0;
  let scale = 1;
  let fitWidth = true;
  const observer = new ResizeObserver(() => layout(true));

  function watchResolution() {
    resolution = matchMedia(`(resolution: ${devicePixelRatio}dppx)`);
    resolution.addEventListener("change", watchResolution, { once: true });
    layout(true);
  }

  function dispose() {
    if (closed) return;
    closed = true;
    clearTimeout(timer);
    reader.abort();
    observer.disconnect();
    resolution?.removeEventListener("change", watchResolution);
    if (tabIndex !== null) host.setAttribute("tabindex", tabIndex);
    for (const item of active) release(item);
    pages = [];
    TextLayer.cleanup();
    if (!port) return;
    // Allow PDF.js to release its fonts and page data, even on a failed load.
    const stop = () => {
      worker?.destroy();
      port.terminate();
    };
    if (!task) return stop();
    const timeout = setTimeout(stop, 1000);
    task.destroy().catch(() => {}).finally(() => {
      clearTimeout(timeout);
      stop();
    });
  }

  function fail(error, reason = "Could not display this PDF. It may be damaged or unsupported.") {
    if (closed) return;
    dispose();
    message.textContent = error?.name === "PasswordException" ? "This PDF requires a password." : reason;
    host.replaceChildren(message);
  }

  function release(item, keepText = false) {
    const view = item.view;
    if (keepText && !view.canvas.width) return;
    view.render?.cancel();
    view.canvas.width = view.canvas.height = 0;
    view.pdf?.cleanup();
    if (keepText) return;
    item.view = null;
    active.delete(item);
    view.text?.cancel();
    view.box.remove();
  }

  function place(item) {
    const { box } = item.view;
    const { cssWidth, cssHeight, step } = item.size;
    // Keep the canvas on the device pixel grid at fractional zoom.
    const left = Math.max(8, (scroll.clientWidth - cssWidth) / 2);
    box.style.left = Math.round(left / step) * step + "px";
    box.style.top = item.top + "px";
    box.style.width = cssWidth + "px";
    box.style.height = cssHeight + "px";
    box.style.setProperty("--total-scale-factor", item.scale * pdfToCss * item.unit.userUnit);
    box.style.setProperty("--scale-round-x", step + "px");
    box.style.setProperty("--scale-round-y", step + "px");
  }

  function mount(item, before) {
    const box = document.createElement("div");
    box.className = "pdf-page";
    box.dataset.page = item.number;
    box.setAttribute("role", "group");
    box.setAttribute("aria-label", `Page ${item.number} of ${pages.length}`);
    const canvas = document.createElement("canvas");
    canvas.width = canvas.height = 0;
    const layer = document.createElement("div");
    layer.className = "pdf-text";
    box.append(canvas, layer);
    stack.insertBefore(box, before);
    item.view = { box, canvas, layer };
    active.add(item);
    place(item);
  }

  async function paint(item) {
    const view = item.view;
    const { canvas, layer } = view;
    view.busy = true;
    painting++;
    try {
      const pdf = await doc.getPage(item.number);
      if (item.view !== view) return;
      view.pdf = pdf;
      const unit = pdf.getViewport({ scale: pdfToCss });
      if (unit.width !== item.unit.width || unit.height !== item.unit.height || unit.userUnit !== item.unit.userUnit) {
        item.unit = unit;
        layout();
        if (item.view !== view) return;
      }
      const viewport = pdf.getViewport({ scale: item.scale * pdfToCss });
      const { w, h, transform } = item.size;
      canvas.width = w;
      canvas.height = h;
      view.render = pdf.render({ canvas, viewport, transform });
      await view.render.promise;
      if (item.view !== view) return;
      try {
        if (view.text) view.text.update({ viewport });
        else {
          view.text = new TextLayer({ textContentSource: pdf.streamTextContent(), container: layer, viewport });
          await view.text.render();
          // Separate the last line from the next page when copying.
          if (layer.lastElementChild?.localName === "span") layer.append(document.createElement("br"));
        }
      } catch {
        // A missing text layer still leaves a readable page.
        layer.replaceChildren();
      }
    } catch (error) {
      if (item.view === view && error.name !== "RenderingCancelledException") {
        view.failed = true;
        view.box.textContent = "Could not display this page.";
      }
    } finally {
      view.busy = false;
      painting--;
      refresh();
    }
  }

  function refresh() {
    if (closed || !pages.length) return;
    const top = scroll.scrollTop;
    const bottom = top + scroll.clientHeight;
    const near = p => p.top < bottom + 160 && p.top + p.size.cssHeight > top - 160;
    // Keep selected text in the document even after its canvas leaves the viewport.
    const selection = getSelection();
    for (const p of active) {
      if (!near(p)) release(p, selection?.containsNode(p.view.box, true));
    }
    const nearby = pages.filter(p => p.view || near(p));
    // Keep DOM order for text selection across pages, including when scrolling up.
    let before = null;
    for (let i = nearby.length - 1; i >= 0; i--) {
      const item = nearby[i];
      if (!item.view) mount(item, before);
      before = item.view.box;
    }
    if (timer) return;
    nearby.sort((a, b) => Math.abs(a.number - current) - Math.abs(b.number - current));
    for (const p of nearby) {
      if (painting >= 2) break;
      const { canvas, busy, failed } = p.view;
      if (near(p) && !busy && !failed && (canvas.width !== p.size.w || canvas.height !== p.size.h)) paint(p);
    }
  }

  function toolbar(target) {
    if (target !== current) {
      number.value = current = target;
      if ((target === 1 && previous.matches(":focus-visible")) ||
          (target === pages.length && next.matches(":focus-visible"))) number.focus();
      previous.disabled = target === 1;
      next.disabled = target === pages.length;
    }
    scale = pages[current - 1].scale;
    zoom.value = Math.round(scale * 100) + "%";
    fit.setAttribute("aria-pressed", String(fitWidth));
    minus.disabled = scale <= 0.25;
    plus.disabled = scale >= 4;
  }

  function position() {
    const item = pages[current - 1];
    scroll.scrollTop = anchor === null ? item.top - 8
      : item.top + anchor * item.size.cssHeight - scroll.clientHeight / 2;
    placed = scroll.scrollTop;
    refresh();
  }

  function layout(resizing = false) {
    if (closed || !pages.length || scroll.clientWidth <= 16) return;
    const width = scroll.clientWidth - 16;
    let top = 8;
    for (const item of pages) {
      const unit = item.unit;
      item.scale = fitWidth ? width / unit.width : scale;
      item.size = canvasSize({ width: unit.width * item.scale, height: unit.height * item.scale });
      item.top = top;
      top += item.size.cssHeight + 8;
    }
    if (!Number.isFinite(top)) return fail();
    stack.style.height = top + "px";
    for (const item of active) place(item);
    if (resizing) {
      clearTimeout(timer);
      timer = setTimeout(() => { timer = null; refresh(); }, 120);
    }
    toolbar(current || 1);
    position();
  }

  scroll.onscroll = () => {
    const top = scroll.scrollTop;
    if (closed || top === placed) return;
    // Only a new scroll changes the reading anchor. A resize may temporarily clamp scrollTop.
    placed = top;
    const center = top + scroll.clientHeight / 2;
    const item = top <= 0 ? pages[0] : top + scroll.clientHeight >= scroll.scrollHeight - 1
      ? pages.at(-1) : pages.find(p => p.top + p.size.cssHeight + 4 >= center);
    anchor = top <= 0 ? null : (center - item.top) / item.size.cssHeight;
    toolbar(item.number);
    refresh();
  };

  function goTo(value) {
    const target = Number(value);
    number.value = current;
    if (!Number.isInteger(target) || target < 1 || target > pages.length) return;
    anchor = null;
    toolbar(target);
    position();
  }

  previous.onclick = () => goTo(current - 1);
  next.onclick = () => goTo(current + 1);
  number.onchange = () => number.value === String(current) || goTo(number.value);
  number.onkeydown = event => {
    if (event.key === "Enter") goTo(number.value);
  };
  function setZoom(factor) {
    fitWidth = !factor;
    if (factor) scale = Math.max(.25, Math.min(4, scale * factor));
    layout();
  }
  minus.onclick = () => setZoom(1 / 1.1);
  plus.onclick = () => setZoom(1.1);
  fit.onclick = () => setZoom();

  reader.onerror = fail;
  reader.onload = async () => {
    try {
      // Supply a real worker port so a blocked worker cannot fall back to the page.
      port = new Worker(new URL("legacy/build/pdf.worker.min.mjs", root), { type: "module" });
      port.onerror = fail;
      worker = new PDFWorker({ port });
      task = getDocument({
        worker, data: new Uint8Array(reader.result),
        cMapUrl: new URL("cmaps/", root).href,
        standardFontDataUrl: new URL("standard_fonts/", root).href,
        wasmUrl: new URL("wasm/", root).href,
        useWorkerFetch: true, useWasm: false, enableHWA: true,
        maxImageSize: 2 ** 27, canvasMaxAreaInBytes: 64 * 1024 * 1024,
      });
      doc = await task.promise;
      if (closed) return;
      if (doc.numPages > 20_000) return fail(null, "Preview is limited to 20,000 pages per PDF.");
      total.textContent = "/ " + doc.numPages;
      number.style.width = Math.max(2, String(doc.numPages).length + 0.5) + "ch";
      // Estimate unseen pages from the first one until their own dimensions arrive.
      const first = await doc.getPage(1);
      if (closed) return;
      const unit = first.getViewport({ scale: pdfToCss });
      pages = Array.from({ length: doc.numPages }, (_, i) => ({ number: i + 1, unit }));
      host.removeAttribute("tabindex");
      host.replaceChildren(bar, scroll);
      observer.observe(scroll);
      watchResolution();
    } catch (error) {
      fail(error);
    }
  };
  reader.readAsArrayBuffer(blob);
  return dispose;
}
