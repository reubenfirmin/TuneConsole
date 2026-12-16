(() => {
  function start() {
    const initialBanner = document.getElementById('storage-maintenance');
    const initialActive = initialBanner?.dataset.active === 'true' ||
      (initialBanner ? !initialBanner.hidden : false);
    const initialPhase = initialBanner?.dataset.phase || 'idle';
    document.documentElement.dataset.libraryWritesPaused = initialActive ? 'true' : 'false';
    let pending = false, pollTimer = null, pollDelay = 0;
    let lastState = initialBanner ? {active: initialActive, phase: initialPhase} : null;
    function schedule(delay) {
      if (pollTimer !== null && pollDelay === delay) return;
      if (pollTimer !== null) { clearInterval(pollTimer); pollTimer = null; pollDelay = 0; }
      if (delay > 0 && !document.hidden) {
        pollDelay = delay;
        pollTimer = window.setInterval(refresh, delay);
      }
    }
    function syncSchedule(state) {
      lastState = state || lastState;
      const busy = Boolean(lastState && (lastState.active || lastState.warning || lastState.banner_message ||
        (lastState.phase && lastState.phase !== 'idle')));
      if (document.hidden) schedule(0);
      else if (busy) schedule(2000);
      else if (window.playbackStatus?.isConnected?.()) schedule(0);
      else schedule(15000);
    }
    function applyState(state) {
      if (!state) return;
      const paused = state.active ? 'true' : 'false';
      if (document.documentElement.dataset.libraryWritesPaused !== paused) {
        document.documentElement.dataset.libraryWritesPaused = paused;
      }
      const banner = document.getElementById('storage-maintenance');
      if (banner) {
        const message = state.warning ? '' : state.banner_message || '';
        if (banner.getAttribute('role') !== 'status') banner.setAttribute('role', 'status');
        if (banner.getAttribute('aria-live') !== 'polite') banner.setAttribute('aria-live', 'polite');
        if (banner.dataset.warning !== 'false') banner.dataset.warning = 'false';
        if (banner.textContent !== message) banner.textContent = message;
        banner.hidden = !message;
      }
      if (Array.isArray(state.auth_labels)) {
        window.dispatchEvent(new CustomEvent('auth-checked', {detail: {labels: state.auth_labels}}));
      }
      syncSchedule(state);
    }
    async function refresh() {
      if (pending || document.hidden) return;
      pending = true;
      try {
        const response = await fetch('/storage-maintenance/status', {cache: 'no-store'});
        if (!response.ok) return;
        applyState(await response.json());
      } catch (_) {
        // Preserve the last known recording state during a temporary disconnect.
      } finally {
        pending = false;
      }
    }
    window.playbackStatus?.subscribeMaintenance?.(true);
    window.addEventListener('maintenance-status', (event) => { applyState(event.detail); });
    window.addEventListener('bridge-status', () => { syncSchedule(); });
    syncSchedule(lastState);
    if (initialActive || !window.playbackStatus) refresh();
    document.addEventListener('visibilitychange', () => {
      if (!document.hidden && (!window.playbackStatus?.isConnected?.() || lastState?.active ||
          (lastState?.phase && lastState.phase !== 'idle'))) refresh();
      else syncSchedule();
    });
  }
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', start);
  else start();
})();
