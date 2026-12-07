(() => {
  function start() {
    let pending = false;
    async function refresh() {
      if (pending || document.hidden) return;
      pending = true;
      try {
        const response = await fetch('/storage-maintenance/status', {cache: 'no-store'});
        if (!response.ok) return;
        const state = await response.json();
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
      } catch (_) {
        // Preserve the last known recording state during a temporary disconnect.
      } finally {
        pending = false;
      }
    }
    refresh();
    window.setInterval(refresh, 2000);
    document.addEventListener('visibilitychange', () => { if (!document.hidden) refresh(); });
  }
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', start);
  else start();
})();
