export async function pickFiles({ multiple = false, preferFileSystem = true } = {}) {
    if (preferFileSystem && typeof window.showOpenFilePicker === "function") {
        let handles;
        try {
            handles = await window.showOpenFilePicker({ multiple });
        } catch (error) {
            if (error.name === "AbortError") return [];
            throw error;
        }
        return Promise.all(handles.map(handle => handle.getFile()));
    }

    const input = document.createElement("input");
    input.type = "file";
    input.multiple = multiple;
    input.hidden = true;
    // Safari on iOS needs the input in the document to fire change.
    document.body.append(input);
    return new Promise(resolve => {
        input.onchange = () => resolve(Array.from(input.files));
        input.oncancel = () => resolve([]);
        input.click();
    }).finally(() => input.remove());
}
