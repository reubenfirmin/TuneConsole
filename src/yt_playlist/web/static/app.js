// Keep --topbar-h in sync with the real navbar height so sticky table headers pin right below it.
function syncTopbarH() {
  const tb = document.querySelector('.topbar');
  if (tb) {
    const rail = getComputedStyle(tb).position === 'fixed';
    document.documentElement.style.setProperty('--topbar-h', (rail ? 0 : tb.offsetHeight) + 'px');
  }
}
document.addEventListener('alpine:initialized', syncTopbarH);
document.addEventListener('alpine:initialized', () => {
  const topbar = document.querySelector('.topbar');
  if (topbar) new ResizeObserver(syncTopbarH).observe(topbar);
});
window.addEventListener('resize', syncTopbarH);
window.addEventListener('app-page-changed', syncTopbarH);

// Process explicit validation outcomes while retaining the failed request status
// so optimistic controls roll back. HX-Reswap: none preserves the primary target
// while an out-of-band outcome updates the action's controls. Bind on document
// (not document.body): app.js loads in <head>, before <body> exists.
document.addEventListener('htmx:beforeSwap', (e) => {
  if (e.detail.xhr.status === 422) e.detail.shouldSwap = true;
});

function actionOutcome(key) {
  return {
    failedAction: '',
    start() {
      this.$refs.outcome.textContent = '';
    },
    settle(event) {
      const {failed, xhr, requestConfig} = event.detail;
      this.failedAction = failed && xhr.status !== 422 ? requestConfig.path.split('?')[0] : '';
    },
    saveRecovery(event) {
      const state = event.detail?.state;
      if (state) (state.actionOutcomes ||= {})[key] = {
        action: this.failedAction, message: this.$refs.outcome.textContent,
      };
    },
    restoreRecovery(event) {
      const saved = event.detail?.state?.actionOutcomes?.[key];
      // A failed recovery keeps the old controls; it supplies no replacement
      // state and must not erase the action's unresolved indication.
      if (!saved) return;
      this.failedAction = saved.action;
      this.$refs.outcome.textContent = saved.message;
    },
  };
}

function authBanner(initial) {
  // The "session expired" bar, seeded from the server, and updated live by the sync panel so it
  // pops up during an AJAX sync (no page reload needed).
  return {
    labels: initial || [],
    dismissed: false,
    add(label) { if (label && !this.labels.includes(label)) this.labels.push(label); },
  };
}
// One owner for deferred hx-confirm requests. Native modality makes the background inert;
// the owner also contains Tab/shortcuts and releases the request if its invoker disappears.
let pendingConfirmation = null;
document.addEventListener('htmx:confirm', (e) => {
  const question = e.detail.question;
  if (!question) return;                       // no hx-confirm on this element: proceed normally
  e.preventDefault();                          // suppress htmx's native confirm
  if (pendingConfirmation) return;

  const invoker = e.detail.elt || e.target;
  if (!invoker?.isConnected) return;
  let issueRequest = e.detail.issueRequest;
  const dialog = document.createElement('dialog');
  dialog.className = 'modal shared-confirmation';
  dialog.setAttribute('aria-modal', 'true');
  dialog.setAttribute('aria-labelledby', 'shared-confirmation-title');
  dialog.setAttribute('aria-describedby', 'shared-confirmation-question');
  dialog.innerHTML =
    '<h3 id="shared-confirmation-title">Confirm</h3><p id="shared-confirmation-question"></p>' +
    '<div class="modal-actions">' +
    '<button type="button" class="btn-ghost" data-act="cancel">Cancel</button>' +
    '<button type="button" data-act="ok" autofocus>Confirm</button>' +
    '</div>';
  dialog.querySelector('p').textContent = question;   // textContent: never inject markup

  let finished = false;
  const close = (confirmed = false) => {
    if (finished) return;
    finished = true;
    observer.disconnect();
    document.removeEventListener('htmx:beforeCleanupElement', onCleanup);
    dialog.removeEventListener('close', onClose);
    const request = confirmed && invoker.isConnected ? issueRequest : null;
    issueRequest = null;
    pendingConfirmation = null;
    dialog.close();
    dialog.remove();
    if (invoker.isConnected) invoker.focus({preventScroll: true});
    request?.(true);                            // skip htmx's confirm check, avoiding recursion
  };
  const onCleanup = event => {
    if (event.detail.elt?.contains(invoker)) close();
  };
  const onClose = () => close();
  const observer = new MutationObserver(() => {
    if (!invoker.isConnected || !dialog.isConnected) close();
  });
  dialog.addEventListener('keydown', event => {
    event.stopPropagation();                   // background document/window shortcuts stay idle
    if (event.key === 'Escape') { event.preventDefault(); close(); }
    if (event.key === 'Tab') {
      const buttons = [...dialog.querySelectorAll('button')];
      const index = buttons.indexOf(document.activeElement);
      event.preventDefault();
      buttons[(index + (event.shiftKey ? -1 : 1) + buttons.length) % buttons.length].focus();
    }
  });
  dialog.addEventListener('cancel', event => { event.preventDefault(); close(); });
  dialog.addEventListener('close', onClose);
  dialog.addEventListener('click', event => {
    const bounds = dialog.getBoundingClientRect();
    if (event.target === dialog && (event.clientX < bounds.left || event.clientX > bounds.right
        || event.clientY < bounds.top || event.clientY > bounds.bottom)) close();
  });
  dialog.querySelector('[data-act="cancel"]').addEventListener('click', () => close());
  dialog.querySelector('[data-act="ok"]').addEventListener('click', () => close(true));
  document.addEventListener('htmx:beforeCleanupElement', onCleanup);
  document.body.appendChild(dialog);
  pendingConfirmation = dialog;
  observer.observe(document.body, {childList: true, subtree: true});
  dialog.showModal();
});

// Shared cached genre-taxonomy fetch across Home, Road Trip, and Clusters.
(function () {
  const genreCache = new Map();
  window.tcGenres = function (url = '/home/genres') {
    if (url === '/home/genres' && window.__genreOpts) return Promise.resolve({options: window.__genreOpts});
    if (!genreCache.has(url)) {
      const pending = fetch(url).then(r => {
        if (!r.ok) throw new Error('Genre fetch unavailable');
        return r.json();
      }).then(data => {
        if (url === '/home/genres') window.__genreOpts = data.options || [];
        return data;
      }).catch(error => {
        genreCache.delete(url);
        throw error;
      });
      genreCache.set(url, pending);
    }
    return genreCache.get(url);
  };

  // Shared genre-tag badge DOM node used by playlist live-enrichment and song-action updates.
  window.tcGenreBadge = function (genre) {
    const label = document.createElement('span');
    label.className = genre ? 'gtag' : 'muted ghint';
    if (genre) {
      const text = document.createElement('span');
      text.className = 'gtag-label';
      text.textContent = genre;
      label.title = genre;
      label.append(text);
    } else {
      label.textContent = '—';
    }
    return label;
  };

  // Shared responsive row-clamping observer for Home catalog and new-artist grids.
  const clampObservers = new Map();
  window.tcClampGrid = function (id, rows) {
    const teardown = () => {
      const existing = clampObservers.get(id);
      if (existing) { existing.disconnect(); clampObservers.delete(id); }
    };
    teardown();
    const grid = document.getElementById(id);
    if (!grid) return;
    const clamp = () => {
      if (!grid.isConnected) { teardown(); return; }
      if (!grid.getClientRects().length) return;
      const items = Array.from(grid.children);
      if (!items.length) return;
      const tops = items.map(el => el.offsetTop);
      const top0 = tops[0];
      const cols = Math.max(1, tops.filter(t => t === top0).length);
      const limit = rows * cols;
      items.forEach((el, i) => {
        const next = i < limit ? '' : 'none';
        if (el.style.display !== next) el.style.display = next;
      });
    };
    const observer = new ResizeObserver(clamp);
    clampObservers.set(id, observer);
    observer.observe(grid);
    window.addEventListener('app-page-leaving', teardown, {once: true});
    window.addEventListener('pagehide', teardown, {once: true});
  };
})();
