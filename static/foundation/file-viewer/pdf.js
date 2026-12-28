import { getDocument, PDFWorker } from "./vendor/pdfjs/6.3.289/legacy/build/pdf.min.mjs";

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
  const canvas = document.createElement("canvas");
  scroll.append(canvas);

  const tabIndex = host.getAttribute("tabindex");
  let port, worker, task, doc, page, render, timer, resolution;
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
    render?.cancel();
    canvas.width = canvas.height = 0;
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

  function fail(error) {
    if (closed) return;
    dispose();
    message.textContent = error?.name === "PasswordException"
      ? "This PDF requires a password."
      : "Could not display this PDF. It may be damaged or unsupported.";
    host.replaceChildren(message);
  }

  async function paint(viewport, size) {
    try {
      render?.cancel();
      canvas.width = size.w;
      canvas.height = size.h;
      render = page.render({ canvas, viewport, transform: size.transform });
      await render.promise;
    } catch (error) {
      if (error.name !== "RenderingCancelledException") fail(error);
    }
  }

  function layout(resizing = false) {
    if (closed || !page || scroll.clientWidth <= 16) return;
    const oldHeight = canvas.offsetHeight;
    const top = scroll.scrollTop;
    const center = (top + scroll.clientHeight / 2) / (oldHeight || 1);
    if (fitWidth) scale = (scroll.clientWidth - 16) / page.getViewport({ scale: pdfToCss }).width;
    const viewport = page.getViewport({ scale: scale * pdfToCss });
    if (!(viewport.width > 0 && viewport.height > 0 && Number.isFinite(viewport.width * viewport.height))) return fail();
    const size = canvasSize(viewport);
    zoom.value = Math.round(scale * 100) + "%";
    fit.setAttribute("aria-pressed", String(fitWidth));
    minus.disabled = scale <= 0.25;
    plus.disabled = scale >= 4;
    canvas.style.width = size.cssWidth + "px";
    canvas.style.height = size.cssHeight + "px";
    // Chromium resamples the canvas if its left margin falls between device pixels.
    const left = Math.max(8, (scroll.clientWidth - size.cssWidth) / 2);
    canvas.style.marginLeft = Math.round(left / size.step) * size.step + "px";
    if (top && oldHeight) scroll.scrollTop = center * size.cssHeight - scroll.clientHeight / 2;
    clearTimeout(timer);
    if (resizing && render && canvas.width === size.w && canvas.height === size.h) return;
    timer = setTimeout(() => paint(viewport, size), resizing ? 120 : 0);
  }

  async function goTo(value) {
    const target = Number(value);
    number.value = current;
    if (!Number.isInteger(target) || target < 1 || target > doc.numPages || target === current) return;
    number.value = current = target;
    if ((target === 1 && previous.matches(":focus-visible")) ||
        (target === doc.numPages && next.matches(":focus-visible"))) number.focus();
    previous.disabled = target === 1;
    next.disabled = target === doc.numPages;
    scroll.setAttribute("aria-label", `Page ${target} of ${doc.numPages}`);
    clearTimeout(timer);
    render?.cancel();
    render = null;
    page?.cleanup();
    page = null;
    canvas.width = canvas.height = 0;
    scroll.scrollTo(0, 0);
    try {
      const loaded = await doc.getPage(target);
      if (closed || target !== current) return;
      page = loaded;
      layout();
    } catch (error) {
      if (target === current) fail(error);
    }
  }

  previous.onclick = () => goTo(current - 1);
  next.onclick = () => goTo(current + 1);
  number.onchange = () => goTo(number.value);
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
      total.textContent = "/ " + doc.numPages;
      number.style.width = Math.max(2, String(doc.numPages).length + 0.5) + "ch";
      host.removeAttribute("tabindex");
      host.replaceChildren(bar, scroll);
      observer.observe(scroll);
      watchResolution();
      goTo(1);
    } catch (error) {
      fail(error);
    }
  };
  reader.readAsArrayBuffer(blob);
  return dispose;
}
