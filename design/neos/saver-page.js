// Single frame clock, owned by the runner. Preview captures never consume an action.
(() => {
  const scene = document.body.dataset.scene;
  const canvas = document.querySelector("canvas");
  let drawing, previous;
  window.render = () => {
    const {options, frame} = DATA;
    const palette = scene === "aquarium" ? options.water || "coral" : options.ink || "green";
    const key = palette + ":" + options.clock;
    if (key !== previous) {
      drawing = createScreenScene(canvas, scene, palette, options.clock !== "0");
      previous = key;
    }
    if (!frame?.active) return;
    for (const action of frame.actions || []) {
      if ((action.action || action) === "feed") drawing.feed();
    }
    drawing.advance(Math.min(150, frame.dt_ms || 0) / 1000);
  };
  window.render();
})();
