// Schedule at most one paint per frame for a mounted chart. The caller owns
// its drawing and camera, including what to refresh when theme tokens change.
function watchChartCanvas(elements, draw, refreshColors) {
  let frame = null, themeChanged = false;
  function request() {
    if (frame !== null) return;
    frame = requestAnimationFrame(() => {
      frame = null;
      if (themeChanged) {
        themeChanged = false;
        refreshColors();
      }
      draw();
    });
  }
  const resize = new ResizeObserver(request);
  for (const element of elements) resize.observe(element);
  const theme = new MutationObserver(() => { themeChanged = true; request(); });
  theme.observe(document.documentElement, {attributes: true, attributeFilter: ['class', 'style']});
  return {
    request,
    destroy() {
      resize.disconnect();
      theme.disconnect();
      if (frame !== null) cancelAnimationFrame(frame);
    },
  };
}
