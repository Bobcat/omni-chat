// Load the saved appearance before the stylesheets paint the page.
(() => {
  const key = "omni-chat.appearance";
  const options = {
    theme: ["system", "light", "dark"],
    palette: ["warm", "neutral", "cool"],
    responseFont: ["sans", "serif"],
  };
  const defaults = { theme: "light", palette: "warm", responseFont: "serif" };
  let saved;
  try {
    saved = JSON.parse(localStorage.getItem(key));
  } catch {
    // Appearance still works if browser storage is unavailable.
  }
  const appearance = { ...defaults };
  for (const [name, values] of Object.entries(options)) {
    if (values.includes(saved?.[name])) appearance[name] = saved[name];
  }

  const apply = () => Object.assign(document.documentElement.dataset, appearance);
  apply();

  document.addEventListener("DOMContentLoaded", () => {
    const controls = document.querySelector("#appearance-options");
    const summary = document.querySelector("#appearance-summary");
    const radios = Array.from(controls.querySelectorAll("input"));

    function render() {
      for (const radio of radios) radio.checked = appearance[radio.name] === radio.value;
      const label = (name) => radios.find((radio) => radio.name === name && radio.checked)
        .nextElementSibling.textContent;
      summary.textContent = `${label("palette")} · ${label("theme")}`;
    }

    controls.addEventListener("change", ({ target }) => {
      if (!Object.hasOwn(options, target.name) || !options[target.name].includes(target.value)) return;
      appearance[target.name] = target.value;
      apply();
      try {
        localStorage.setItem(key, JSON.stringify(appearance));
      } catch {
        // Keep the new appearance for the rest of the tab's lifetime.
      }
      render();
    });
    render();
  });
})();
