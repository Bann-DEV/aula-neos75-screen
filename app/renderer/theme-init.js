// Runs synchronously in <head> before styles paint: applies saved theme + color-scheme with zero FOUC.
(() => {
  document.documentElement.classList.toggle("darwin", window.neos.platform === "darwin");
  const THEMES = { hades: "dark", selene: "dark", venus: "light", athena: "light" };
  let pref = "hades";
  try {
    pref = localStorage.getItem("neos75-theme") || "hades";
    document.documentElement.dataset.uiStyle = localStorage.getItem("neos75-ui-style") === "renaissance" ? "renaissance" : "glass";
  } catch { /* ignore */ }
  const auto = pref === "auto" || !THEMES[pref];
  const resolved = auto
    ? (window.matchMedia && window.matchMedia("(prefers-color-scheme: light)").matches ? "athena" : "hades")
    : pref;
  /** @type {HTMLMetaElement | null} */
  const meta = document.querySelector('meta[name="color-scheme"]');
  if (meta) meta.content = auto ? "light dark" : THEMES[resolved];
  document.documentElement.dataset.themePref = auto ? "auto" : pref;
  document.documentElement.dataset.theme = resolved;
})();
