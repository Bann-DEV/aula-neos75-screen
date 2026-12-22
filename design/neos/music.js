// Shared by the Néos music pages. The runner omits the JPEG on unchanged frames.
// Read DATA on each render so an in-place style switch can reuse the cached image.
const music = {
  cover(img, enabled = true, tint = enabled, entry = null) {
    const artwork = DATA.has_media && (entry?.src ?? DATA.artwork);
    const color = entry?.color ?? DATA.artwork_color;
    const src = enabled && artwork ? artwork : "";
    // A late cover or a live toggle can change the available width without changing the text.
    if (document.body.classList.contains("has-art") !== !!src) music.lines.clear();
    document.body.classList.toggle("has-art", !!src);
    widgetDOM.image(img, src);
    const accent = tint && artwork && /^#[0-9a-f]{6}$/i.test(color) ? color : "";
    document.body.classList.toggle("has-accent", !!accent);
    widgetDOM.style(document.body, "--accent", accent);
    return !!src;
  },

  // Drive the record from the host's frame clock. A pause holds the current
  // angle and time spent paused or on another page does not need catching up.
  angle: 0,
  lastFrame: null,
  spin(el, active) {
    const now = DATA.now;
    if (!active || !DATA.playing || !Number.isFinite(now)) {
      music.lastFrame = null;
      return;
    }
    if (music.lastFrame !== null) {
      const dt = Math.max(0, Math.min(250, now - music.lastFrame));
      music.angle = (music.angle + dt * 0.036) % 360;
      widgetDOM.style(el, "--spin", Math.round(music.angle * 2) / 2 + "deg");
    }
    music.lastFrame = now;
  },

  // Fit only when the label, available space or loaded typeface changes. Long names
  // that still don't fit at the minimum size are ellipsized by the page.
  line(el, text, minSize) {
    if (el.textContent === text && music.lines.get(el) === minSize) return;
    widgetDOM.text(el, text);
    music.lines.set(el, minSize);
    music.fit(el, minSize);
  },
  lines: new Map(),
  fit(el, minSize) {
    el.style.removeProperty("font-size");
    if (!minSize || !el.textContent || el.scrollWidth <= el.clientWidth) return;
    const size = parseFloat(getComputedStyle(el).fontSize) * el.clientWidth / el.scrollWidth;
    el.style.fontSize = Math.max(minSize, Math.floor(size)) + "px";
  },

  // All three readouts use the same chrome track and time labels.
  progress() {
    const fraction = DATA.dur ? Math.max(0, Math.min(1, DATA.pos / DATA.dur)) : 0;
    widgetDOM.style(track, "display", DATA.has_media && !DATA.dur ? "none" : "");
    widgetDOM.style(bar, "width", fraction * 100 + "%");
    widgetDOM.style(dot, "left", fraction * 100 + "%");
    widgetDOM.style(dot, "display", DATA.dur ? "" : "none");
    widgetDOM.text(pos, mmss(DATA.pos));
    widgetDOM.text(dur, DATA.dur ? mmss(DATA.dur) : "--:--");
  },
};
document.fonts.addEventListener("loadingdone", () => {
  for (const [el, minSize] of music.lines) music.fit(el, minSize);
});
