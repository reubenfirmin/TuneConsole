function activateEnrichmentRun(series) {
  const chart = series.closest('.enrich-run-chart');
  if (!chart || series.classList.contains('is-active')) return;
  chart.querySelectorAll('.enrich-series.is-active').forEach(run => run.classList.remove('is-active'));
  series.classList.add('is-active');
}

document.addEventListener('pointermove', event => {
  const series = event.target.closest?.('.enrich-series');
  if (series) activateEnrichmentRun(series);
});
document.addEventListener('focusin', event => {
  const series = event.target.closest?.('.enrich-series');
  if (series) activateEnrichmentRun(series);
});
document.addEventListener('pointerleave', event => {
  const chart = event.target;
  if (!chart.classList?.contains('enrich-run-chart')) return;
  const focused = chart.querySelector('.enrich-series:focus');
  if (focused) activateEnrichmentRun(focused);
}, true);
document.addEventListener('htmx:beforeSwap', event => {
  const target = event.detail.target;
  if (target?.id !== 'enrich-stats') return;
  const focused = document.activeElement;
  if (target.contains(focused)) target.dataset.enrichFocusedId = focused.id;
  else if (focused !== document.body) delete target.dataset.enrichFocusedId;
  // A second poll can start while the first swap has briefly left focus on the body.
  const active = target.querySelector('.enrich-series.is-active');
  if (active) target.dataset.enrichActiveId = active.id;
});
function restoreEnrichmentRun(event) {
  const target = event.detail.target;
  if (target?.id !== 'enrich-stats') return;
  // The chart is replaced on each poll, so restore the inspected run and keyboard focus by ID.
  const active = document.getElementById(target.dataset.enrichActiveId);
  if (active && target.contains(active)) activateEnrichmentRun(active);
  const focused = document.getElementById(target.dataset.enrichFocusedId);
  if (focused && target.contains(focused)) {
    focused.focus({preventScroll: true});
    if (focused.classList.contains('enrich-series')) activateEnrichmentRun(focused);
  }
}
document.addEventListener('htmx:afterSwap', restoreEnrichmentRun);
document.addEventListener('htmx:afterSettle', restoreEnrichmentRun);
