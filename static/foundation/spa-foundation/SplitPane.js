// The grid sets the default width of its right column when --split-width is absent.
export function bindSplitPane(handle, { minLeft = 100, minRight = 100, storageKey } = {}) {
    const grid = handle.parentElement;
    const events = new AbortController();
    const on = (type, listener) => handle.addEventListener(type, listener, { signal: events.signal });
    let preferred, current, drag;
    try {
        const saved = storageKey && Number(localStorage.getItem(storageKey));
        if (Number.isFinite(saved) && saved > 0) preferred = saved;
    } catch {}

    function render(requested = preferred) {
        if (!handle.offsetWidth) return preferred;
        const width = grid.clientWidth;
        if (requested === undefined) {
            grid.style.removeProperty("--split-width");
            const rect = handle.getBoundingClientRect();
            current = Math.round(grid.getBoundingClientRect().left + grid.clientLeft + width - rect.left - rect.width / 2);
        } else {
            current = Math.min(width - minLeft, Math.max(minRight, Math.round(requested)));
            grid.style.setProperty("--split-width", current + "px");
        }
        handle.setAttribute("aria-valuemin", minLeft);
        handle.setAttribute("aria-valuemax", width - minRight);
        handle.setAttribute("aria-valuenow", width - current);
        return current;
    }

    function save() {
        if (!storageKey) return;
        try {
            if (preferred === undefined) localStorage.removeItem(storageKey);
            else localStorage.setItem(storageKey, preferred);
        } catch {}
    }

    on("pointerdown", event => {
        if (event.button !== 0 || drag) return;
        event.preventDefault();
        handle.setPointerCapture(event.pointerId);
        drag = { id: event.pointerId, x: event.clientX, width: current ?? render() };
    });
    on("pointermove", event => {
        if (drag?.id === event.pointerId) preferred = render(drag.width + drag.x - event.clientX);
    });
    on("lostpointercapture", event => {
        if (drag?.id !== event.pointerId) return;
        drag = null;
        save();
    });
    on("dblclick", () => {
        preferred = undefined;
        render();
        save();
    });
    on("keydown", event => {
        if (!["ArrowLeft", "ArrowRight"].includes(event.key)) return;
        event.preventDefault();
        preferred = render((current ?? render()) + (event.key === "ArrowLeft" ? 1 : -1) * (event.shiftKey ? 48 : 16));
        save();
    });

    const observer = new ResizeObserver(() => render());
    observer.observe(grid);
    observer.observe(handle);
    return () => { observer.disconnect(); events.abort(); };
}
