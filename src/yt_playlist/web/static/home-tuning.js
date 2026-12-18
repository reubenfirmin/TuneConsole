// A genre row's subgenre drill-down toggle. The open/closed state is kept per-family on `window`
// (not localStorage: it's session-scoped, not worth persisting across targeted bar-list swaps).
// Family name comes from
// data-fam (safe for any name; no string interpolation into the expression).
var homeTuningEvents;
homeTuningEvents?.abort();
homeTuningEvents = new AbortController();

function fpGenre() {
  return {
    open: false,
    fam: '',
    // Capture the family name at init, where $el is the component root (in a method fired from the
    // button's @click, $el would be the button instead, which has no data-fam).
    init() {
      this.fam = this.$el.dataset.fam || '';
      this.open = !!(window.__fpOpen && window.__fpOpen[this.fam]);
    },
    toggle() {
      this.open = !this.open;
      (window.__fpOpen = window.__fpOpen || {})[this.fam] = this.open;
    },
  };
}

// Live center-anchored fill for the Home nudge sliders (#2): update --p (thumb position as a %) on
// drag so the track fills from neutral out to the thumb in real time. Delegated on document so it
// covers sliders re-rendered by htmx swaps; the initial value is set inline per-render server-side.
document.addEventListener('input', function (e) {
  var s = e.target;
  if (s && s.classList && (s.classList.contains('fp-slider') || s.classList.contains('fp-breadth-slider'))) {
    var pct = (s.value - s.min) / (s.max - s.min) * 100;
    s.style.setProperty('--p', pct + '%');
  }
}, {signal: homeTuningEvents.signal});

// Read actual displayed themes, including a single-card refresh, instead of inferring them from
// the preference sliders or a different browser tab's last request.
function homePoolExclusions() {
  return JSON.stringify(Array.from(document.querySelectorAll('#home-mode-cards [data-tracks]'))
    .flatMap(card => JSON.parse(card.dataset.tracks).map(track => track.key).filter(Boolean)));
}

function homeOfferedGenres() {
  const genres = new Set();
  // HTMX temporarily preserves a skeleton's CSS classes when it becomes a ready card.
  // Its genre metadata is current immediately, including before the swap settles.
  document.querySelectorAll('#home-mode-cards [data-genres]').forEach(card => {
    try {
      JSON.parse(card.dataset.genres).forEach(g => { if (typeof g === 'string' && g) genres.add(g); });
    } catch (_) { /* A card without metadata cannot establish its genre. */ }
  });
  return [...genres].sort();
}

var mixTuningDeadline = mixTuningDeadline || 0;
var mixTuningTimer;
var mixTuningPanel;
var mixTuningRefreshing = mixTuningRefreshing || false;

function syncMixTuningIndicator(active = null) {
  const panel = document.getElementById('fingerprint');
  if (!panel) return;
  if (active !== null) panel.dataset.tuningActive = active;
  const set = panel.dataset.tuningActive === 'true' ||
    !!panel.querySelector('#home-genre-options input:checked');
  panel.querySelector('.fp-tuning-dot').hidden = !set;
  panel.querySelector('.fp-collapse').title = 'Tune these mixes' + (set ? ' (adjustments active)' : '');
  panel.querySelector('#fp-tuning-status').textContent = set ? 'Mix adjustments are active.' : '';
}

function scheduleMixTuningExpiry(seconds) {
  clearTimeout(mixTuningTimer);
  mixTuningDeadline = seconds > 0 ? Date.now() + seconds * 1000 : 0;
  if (mixTuningDeadline) mixTuningTimer = setTimeout(refreshExpiredMixTuning, seconds * 1000);
}

function refreshExpiredMixTuning() {
  if (mixTuningRefreshing || !document.getElementById('fingerprint')) return;
  if (!mixTuningDeadline || Date.now() < mixTuningDeadline) return;
  mixTuningRefreshing = true;
  // The server checks the deadline again, including changes made in another tab.
  htmx.ajax('GET', '/home/fingerprint', {target: '#fingerprint', swap: 'outerHTML'})
    .catch(() => {})
    .finally(() => {
      mixTuningRefreshing = false;
      if (mixTuningDeadline && Date.now() >= mixTuningDeadline) {
        mixTuningTimer = setTimeout(refreshExpiredMixTuning, 30000);
      }
    });
}

function syncMixTuningExpiry() {
  const panel = document.getElementById('fingerprint');
  if (panel === mixTuningPanel) return;
  mixTuningPanel = panel;
  scheduleMixTuningExpiry(Number(panel?.dataset.tuningRemaining || 0));
}

document.addEventListener('alpine:initialized', syncMixTuningExpiry, {signal: homeTuningEvents.signal});
document.addEventListener('htmx:beforeCleanupElement', event => {
  if (event.detail.elt !== mixTuningPanel) return;
  clearTimeout(mixTuningTimer);
  mixTuningPanel = null;
  mixTuningDeadline = 0;
}, {signal: homeTuningEvents.signal});
document.addEventListener('home:mix-settled', syncHomeThemes, {signal: homeTuningEvents.signal});
document.addEventListener('htmx:afterSettle', syncMixTuningExpiry, {signal: homeTuningEvents.signal});
document.addEventListener('htmx:afterRequest', event => {
  syncMixTuningIndicator(event.detail.xhr?.getResponseHeader('X-Mix-Tuning-Active') ?? null);
  const raw = event.detail.xhr?.getResponseHeader('X-Mix-Tuning-Remaining');
  if (raw === null || raw === undefined) return;
  const remaining = Number(raw);
  if (remaining === 0 && mixTuningDeadline && event.detail.target?.id !== 'fingerprint'
      && event.detail.elt?.id !== 'home-vibe-form') {
    // A fragment can notice expiration before the timer; refresh its controls too.
    mixTuningDeadline = Date.now();
    refreshExpiredMixTuning();
  } else {
    // Clearing a vibe already updates its controls below. A zero deadline here
    // means there are no remaining adjustments, rather than an unseen expiry.
    scheduleMixTuningExpiry(remaining);
  }
}, {signal: homeTuningEvents.signal});
document.addEventListener('visibilitychange', () => {
  if (!document.hidden) refreshExpiredMixTuning();
}, {signal: homeTuningEvents.signal});
window.addEventListener('focus', refreshExpiredMixTuning, {signal: homeTuningEvents.signal});

function syncHomeThemes() {
  syncHomeVibe();
  const summary = document.getElementById('home-theme-summary');
  const options = document.getElementById('home-genre-options');
  if (!summary || !options) return;
  const row = document.getElementById('home-mode-cards');
  // Card refreshes describe applied choices, not an unsent draft. Keep the
  // draft's controls and focus until it is successfully applied or replaced.
  const signature = JSON.stringify([row?.dataset.epoch, row?.dataset.genreOptions, row?.dataset.requestedGenres]);
  if (!options.dataset.draft && options.dataset.signature !== signature) {
    options.dataset.signature = signature;
    const available = JSON.parse(row?.dataset.genreOptions || '[]');
    const selected = JSON.parse(row?.dataset.requestedGenres || '[]');
    options.replaceChildren();
    available.forEach(genre => {
      const label = document.createElement('label');
      label.className = 'fp-genre-choice';
      label.style.setProperty('--genre-tint', genre.tint || 'var(--genre-default)');
      const input = document.createElement('input');
      input.type = 'checkbox';
      input.name = 'genres';
      input.value = genre.family;
      input.setAttribute('aria-label', genre.label);
      input.checked = selected.includes(genre.family);
      const name = document.createElement('span');
      const icon = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
      icon.setAttribute('viewBox', '0 0 16 16');
      icon.setAttribute('aria-hidden', 'true');
      icon.setAttribute('focusable', 'false');
      for (const [kind, d] of [['add', 'M8 3.5v9M3.5 8h9'], ['check', 'm3.5 8 3 3 6-6']]) {
        const path = document.createElementNS('http://www.w3.org/2000/svg', 'path');
        path.setAttribute('class', 'fp-genre-' + kind);
        path.setAttribute('d', d);
        icon.append(path);
      }
      name.append(icon, document.createTextNode(genre.label));
      label.append(input, name);
      options.append(label);
    });
    delete summary.dataset.failed;
    filterHomeGenres();
  }
  if (document.getElementById('fp-mixes-panel')?.getAttribute('aria-busy') === 'true') return;
  if (!summary.dataset.failed) {
    summary.textContent = row?.dataset.genreWarning || '';
  }
  updateHomeGenreSelection();
}

function filterHomeGenres() {
  const query = document.getElementById('home-genre-search')?.value.trim().toLowerCase() || '';
  const choices = [...document.querySelectorAll('#home-genre-options .fp-genre-choice')];
  const tokens = query.split(/[\s-]+/).filter(Boolean);
  choices.forEach((choice, index) => {
    choice.hidden = query ? !tokens.every(token => choice.textContent.toLowerCase().includes(token))
      : index >= 12 && !choice.querySelector('input').checked;
  });
  const heading = document.getElementById('home-genre-heading');
  if (heading) heading.textContent = query ? 'Matching genres' : 'Your top genres';
  const empty = document.getElementById('home-genre-empty');
  if (empty) {
    empty.hidden = choices.some(choice => !choice.hidden);
    empty.textContent = choices.length ? 'No matching genres.' : 'Genres will appear when your mixes are ready.';
  }
}

function updateHomeGenreSelection() {
  const form = document.getElementById('home-mix-form');
  if (!form) return;
  const count = form.querySelectorAll('input[name="genres"]:checked').length;
  const busy = document.getElementById('fp-mixes-panel')?.getAttribute('aria-busy') === 'true';
  document.getElementById('home-make-mixes').disabled = busy || (!count && !homeOfferedGenres().length);
  form.querySelector('.fp-submit-label').textContent = count ? 'Make mixes' : 'Shuffle genres';
  const note = document.getElementById('home-genre-count');
  if (note) note.textContent = count ? count + (count === 1 ? ' genre in the mix.' : ' genres in the mix.')
    : 'Room for a happy accident.';
  syncMixTuningIndicator();
}
document.addEventListener('alpine:initialized', syncHomeThemes, {signal: homeTuningEvents.signal});
document.addEventListener('htmx:afterSettle', syncHomeThemes, {signal: homeTuningEvents.signal});
document.addEventListener('change', event => {
  if (event.target.matches('#home-genre-options input')) {
    document.getElementById('home-genre-options').dataset.draft = 'true';
    updateHomeGenreSelection();
    filterHomeGenres();
  }
}, {signal: homeTuningEvents.signal});
// Snapshot before Alpine closes the dialog. Keep the original grid positions
// even after scrolling, including the slot occupied by the neutral control.
function captureVibeMenu(event) {
  const radio = event.target;
  if (!radio.matches('#home-vibe-form input[name="vibe"]')) return;
  const menu = [];
  radio.form.querySelectorAll('input[name="vibe"]').forEach((option, index) => {
    if (!option.value) return;
    const card = option.closest('label');
    const title = card.querySelector('strong').getBoundingClientRect();
    const hit = document.elementFromPoint(title.x + title.width / 2, title.y + title.height / 2);
    if (card.contains(hit)) menu.push([option.value, index + 1]);
  });
  radio.dataset.visibleVibes = JSON.stringify(menu);
}
document.addEventListener('click', captureVibeMenu, {capture: true, signal: homeTuningEvents.signal});
document.addEventListener('htmx:configRequest', event => {
  if (event.detail.elt?.id === 'home-vibe-form') {
    const radio = event.detail.elt.querySelector('input[name="vibe"]:checked');
    if (radio?.dataset.visibleVibes) {
      event.detail.parameters.visible_vibes = radio.dataset.visibleVibes;
      delete radio.dataset.visibleVibes;
    }
    return;
  }
  if (event.detail.elt?.id !== 'home-mix-form') return;
  if (!event.detail.elt.querySelector('input[name="genres"]:checked')) {
    event.detail.path = '/home/other-genres';
    event.detail.parameters.genres = JSON.stringify(homeOfferedGenres());
  }
}, {signal: homeTuningEvents.signal});
document.addEventListener('htmx:beforeRequest', event => {
  if (event.detail.elt?.id !== 'home-mix-form') return;
  document.getElementById('fp-mixes-panel')?.setAttribute('aria-busy', 'true');
  delete document.getElementById('home-theme-summary').dataset.failed;
  updateHomeGenreSelection();
  document.getElementById('home-theme-summary').textContent = '';
}, {signal: homeTuningEvents.signal});
document.addEventListener('htmx:afterRequest', event => {
  if (event.detail.elt?.id !== 'home-mix-form') return;
  document.getElementById('fp-mixes-panel')?.removeAttribute('aria-busy');
  const applied = event.detail.successful && !document.getElementById('home-mode-cards')?.dataset.genreWarning
    && document.querySelector('#home-mode-cards [data-genres]');
  if (applied) {
    const options = document.getElementById('home-genre-options');
    delete options.dataset.draft;
    delete options.dataset.signature;
  }
  if (!event.detail.successful) {
    const summary = document.getElementById('home-theme-summary');
    summary.dataset.failed = 'true';
    summary.textContent = 'Couldn’t make your mixes. Try again.';
  }
  syncHomeThemes();
  if (applied) {
    window.dispatchEvent(new CustomEvent('home-mixes-applied'));
  }
}, {signal: homeTuningEvents.signal});

var homeVibeUpdate;

function dismissHomeVibeFeedback() {
  homeVibeUpdate?.feedback?.setAttribute('hidden', '');
}

function clearHomeVibeFeedback() {
  dismissHomeVibeFeedback();
  homeVibeUpdate = null;
}

function homeVibeFeedback() {
  return {
    destroy() {
      if (homeVibeUpdate?.feedback === this.$el) clearHomeVibeFeedback();
    },
  };
}

function syncHomeVibe() {
  const panel = document.getElementById('fingerprint');
  if (!panel) return;
  const row = document.getElementById('home-mode-cards');
  const vibe = homeVibeUpdate?.value ?? row?.dataset.vibe ?? panel.dataset.vibe ?? '';
  panel.querySelectorAll('#home-vibe-form input').forEach(input => { input.checked = input.value === vibe; });
  window.dispatchEvent(new CustomEvent('home-vibe-sync', {detail: vibe}));
}

function holdsVibeSwap(row) {
  return row.querySelector('[data-generation-pending]');
}

function showDeferredLiveVibe() {
  const update = homeVibeUpdate;
  const row = document.getElementById('home-mode-cards');
  if (!update?.html || !row || holdsVibeSwap(row)) return;
  clearHomeVibeFeedback();
  htmx.swap(row, update.html, {swapStyle: 'outerHTML'}, {afterSettleCallback: syncHomeVibe});
}

document.addEventListener('mix-save-settled', showDeferredLiveVibe, {signal: homeTuningEvents.signal});
document.addEventListener('htmx:afterSettle', showDeferredLiveVibe, {signal: homeTuningEvents.signal});

document.addEventListener('htmx:beforeSend', event => {
  const detail = event.detail;
  if (detail.elt?.id !== 'home-vibe-form') {
    if (detail.requestConfig?.verb === 'post' && ['home-mode-cards', 'fingerprint'].includes(detail.target?.id)) {
      clearHomeVibeFeedback();
    }
    return;
  }
  const selected = event.detail.elt.querySelector('input:checked');
  const feedback = document.getElementById('home-vibe-feedback');
  const request = event.detail.xhr;
  const update = homeVibeUpdate = {feedback, request, value: selected?.value || ''};
  if (feedback) {
    const label = selected?.closest('label')?.querySelector('strong')?.textContent.trim();
    feedback.querySelector('strong').textContent = update.value && label
      ? 'Adjusting your mixes for ' + label + '…' : 'Adjusting your mixes…';
    feedback.hidden = false;
  }
  // The form can be replaced while the request is running. The XHR still ends.
  request.addEventListener('loadend', () => {
    if (homeVibeUpdate !== update) return;
    dismissHomeVibeFeedback();
    if (update.html) showDeferredLiveVibe();
    else clearHomeVibeFeedback();
    syncHomeVibe();
  }, {once: true});
  window.dispatchEvent(new CustomEvent('home-vibe-saving'));
}, {signal: homeTuningEvents.signal});
document.addEventListener('htmx:afterRequest', event => {
  if (event.detail.elt?.matches('.fp-slider, .fp-breadth-slider')) {
    const status = document.getElementById('home-preference-status');
    if (status) status.textContent = event.detail.successful ? 'Freshly adjusted. Find your next mix.'
      : 'Couldn’t update your mixes. Try that adjustment again.';
  }
}, {signal: homeTuningEvents.signal});

document.addEventListener('htmx:beforeSwap', event => {
  const detail = event.detail;
  if (homeVibeUpdate?.request === detail.xhr && detail.shouldSwap && holdsVibeSwap(detail.target)) {
    homeVibeUpdate.html = detail.serverResponse;
    detail.shouldSwap = false;
  }
}, {signal: homeTuningEvents.signal});

// Remember the taste panel's open/closed state across page loads and fragment swaps.
function fpPanel() {
  return {
    // Power-user control: compact on first encounter; an explicit expansion remains remembered.
    collapsed: localStorage.getItem('fp_collapsed') !== '0',
    tab: ['vibe', 'mixes', 'preferences'].includes(sessionStorage.getItem('fp_tuning_tab')) ? sessionStorage.getItem('fp_tuning_tab') : 'vibe',
    vibe: '', pendingVibeTab: false,
    get vibesAvailable() { return this.growth?.vibes_access === true; },
    init() {
      this.vibe = this.$el.dataset.vibe || '';
      if (this.tab === 'vibe' && !this.vibesAvailable) this.tab = 'mixes';
      this.$watch('vibesAvailable', available => {
        if (!available && this.tab === 'vibe') this.selectTab('mixes');
        if (available && this.pendingVibeTab && this.$refs.dialog.open && document.activeElement === this.$refs.mixesTab) {
          this.selectTab('vibe', true);
        }
      });
      this._saveRecovery = event => this.saveRecovery(event);
      this._restoreRecovery = event => this.restoreRecovery(event);
      window.addEventListener('app-page-leaving', this._saveRecovery);
      window.addEventListener('app-page-changed', this._restoreRecovery);
      if (window._pendingMixControlsRecovery) {
        const saved = window._pendingMixControlsRecovery;
        window._pendingMixControlsRecovery = null;
        this.$nextTick(() => this.restoreRecovery({detail: {state: {homeMixControls: saved}}}));
      } else if (!this.collapsed) this.$nextTick(() => this.show());
    },
    destroy() {
      this._dialogRequest?.abort();
      window.removeEventListener('app-page-leaving', this._saveRecovery);
      window.removeEventListener('app-page-changed', this._restoreRecovery);
    },
    saveRecovery(event) {
      if (!event.detail?.state) {
        window._pendingMixControlsRecovery = null;
        return;
      }
      const options = this.$el.querySelector('#home-genre-options');
      if (!options) return;
      const focused = document.activeElement;
      const saved = {
        options: options.dataset.draft ? options : null,
        search: this.$el.querySelector('#home-genre-search').value,
        open: this.$refs.dialog.open,
        focusId: this.$el.contains(focused) ? focused.id : '',
        focusGenre: options.contains(focused) ? focused.value : null,
      };
      event.detail.state.homeMixControls = saved;
      window._pendingMixControlsRecovery = saved;
    },
    async restoreRecovery(event) {
      const state = event.detail?.state?.homeMixControls;
      if (!state) return;
      window._pendingMixControlsRecovery = null;
      if (!await this.loadDialog()) return;
      // A quiet page reconciliation must not turn an edited draft back into
      // applied choices. Keep its actual inputs, including unchecked choices.
      if (state.options) this.$el.querySelector('#home-genre-options').replaceWith(state.options);
      this.$el.querySelector('#home-genre-search').value = state.search;
      syncHomeThemes();
      filterHomeGenres();
      if (state.open) {
        await this.show();
        const focused = state.focusGenre !== null
          ? this.$el.querySelector('#home-genre-options input[value="' + CSS.escape(state.focusGenre) + '"]')
          : state.focusId ? this.$el.querySelector('#' + CSS.escape(state.focusId)) : null;
        focused?.focus({preventScroll: true});
      }
    },
    selectTab(name, focus = false) {
      this.pendingVibeTab = false;
      if (name === 'vibe' && !this.vibesAvailable) name = 'mixes';
      this.tab = name;
      sessionStorage.setItem('fp_tuning_tab', name);
      if (focus) this.$nextTick(() => this.$refs[name + 'Tab'].focus());
    },
    moveTab(direction) {
      const tabs = this.vibesAvailable ? ['vibe', 'mixes', 'preferences'] : ['mixes', 'preferences'];
      this.selectTab(tabs[(tabs.indexOf(this.tab) + direction + tabs.length) % tabs.length], true);
    },
    async loadDialog() {
      const dialog = this.$refs.dialog;
      if (dialog.querySelector('.fp-dialog-head')) return true;
      if (!this._dialogLoad) {
        const request = new AbortController();
        this._dialogRequest = request;
        this._dialogLoad = fetch('/home/fingerprint?dialog=true', {
          signal: AbortSignal.any([request.signal, AbortSignal.timeout(10000)]),
        }).then(async response => {
          if (!response.ok || response.headers.has('X-Read-Pending')) return false;
          const html = await response.text();
          if (!dialog.isConnected || request.signal.aborted) return false;
          dialog.innerHTML = html;
          htmx.process(dialog);
          syncHomeThemes();
          await this.$nextTick();
          return true;
        }).catch(() => false).finally(() => {
          this._dialogRequest = null;
          this._dialogLoad = null;
        });
      }
      return this._dialogLoad;
    },
    async show(preferred = null) {
      this._showDialog = true;
      if (!await this.loadDialog() || !this._showDialog || !this.$el.isConnected) return;
      preferred ??= sessionStorage.getItem('fp_tuning_tab') || 'vibe';
      if (preferred === 'vibe' && this.vibesAvailable) this.selectTab('vibe');
      this.pendingVibeTab = preferred === 'vibe' && !this.vibesAvailable;
      this.collapsed = false;
      localStorage.setItem('fp_collapsed', '0');
      if (!this.$refs.dialog.open) this.$refs.dialog.showModal();
      this.$refs[this.tab + 'Tab'].focus();
      if (!this.vibesAvailable) this.$dispatch('home-vibes-access-request');
    },
    close() {
      this._showDialog = false;
      this.pendingVibeTab = false;
      const wasOpen = this.$refs.dialog.open;
      this.$refs.dialog.close();
      this.collapsed = true;
      localStorage.setItem('fp_collapsed', '1');
      if (wasOpen) this.$refs.launcher.focus({preventScroll: true});
    },
    dismissBackdrop(event) {
      if (event.target !== this.$refs.dialog) return;
      const rect = this.$refs.dialog.getBoundingClientRect();
      if (event.clientX < rect.left || event.clientX > rect.right ||
          event.clientY < rect.top || event.clientY > rect.bottom) this.close();
    },
    trapFocus(event) {
      const controls = [...this.$refs.dialog.querySelectorAll('button, input, select, textarea, a[href], [tabindex]')]
        .filter(el => el.tabIndex >= 0 && !el.matches(':disabled') && el.getClientRects().length);
      const first = controls[0], last = controls[controls.length - 1];
      if ((event.shiftKey && document.activeElement === first) ||
          (!event.shiftKey && document.activeElement === last)) {
        event.preventDefault();
        (event.shiftKey ? last : first)?.focus();
      }
    },
  };
}

// Home taste-bar genre picker: an autosuggest combo (same widget family as the Clusters genre
// filter) for pinning a steerable genre bar. The full taxonomy is fetched once and cached on
// `window`, then filtered CLIENT-SIDE so typing, reset, and close are instant (the old server-htmx
// search left stale "Add" rows behind on clear).
//
// A pick POSTs to /home/fingerprint/add and swaps ONLY #fp-genre-bars with the server's re-rendered
// bars (the new one included), then re-processes that subtree for htmx. Deliberately a plain fetch +
// innerHTML (not htmx.ajax targeting #home-feed): swapping the whole feed would destroy and recreate
// THIS component on every add, and that destroy/re-init churn is what made adds land only sometimes.
// Keeping the picker outside the swapped region makes every add reliable.
function genrePicker() {
  return {
    opts: [], query: '', open: false, sel: -1, loaded: false,
    load() {
      if (this.loaded) return;
      window.tcGenres('/home/genres').then(d => {
        this.opts = d.options || [];
        this.loaded = true;
      }).catch(() => {});
    },
    suggest() {
      const q = this.query.trim().toLowerCase();
      if (!q) return this.opts.slice(0, 10);                 // favorite genres before typing
      // Tokenized, order-independent match: every word you type must appear somewhere in the name, so
      // "rock post", "rock-post" and "post rock" all find "post-rock" (a plain substring wouldn't).
      const toks = q.split(/[^a-z0-9]+/).filter(Boolean);
      return this.opts.filter(o => { const n = (o.name + ' ' + (o.label || '')).toLowerCase(); return toks.every(t => n.includes(t)); })
        .slice(0, 10);
    },
    move(d) { const n = this.suggest().length; if (n) this.sel = (this.sel + d + n) % n; },
    choose() { const o = this.suggest()[this.sel >= 0 ? this.sel : 0]; if (o) this.pick(o.name); },
    pick(name) {
      this.reset();
      fetch('/home/fingerprint/add', {
        method: 'POST',
        headers: { 'Content-Type': 'application/x-www-form-urlencoded' },
        body: 'axis=genre:' + encodeURIComponent(name),
      }).then(r => {
        if (!r.ok) return null;
        syncMixTuningIndicator(r.headers.get('X-Mix-Tuning-Active'));
        const remaining = r.headers.get('X-Mix-Tuning-Remaining');
        if (remaining !== null) scheduleMixTuningExpiry(Number(remaining));
        return r.text();
      }).then(html => {
        if (html === null) return;
        const bars = document.getElementById('fp-genre-bars');
        if (!bars) return;
        bars.innerHTML = html;                       // server-rendered bars (dedup + order correct)
        if (window.htmx) htmx.process(bars);         // wire the bars' hx-* sliders / expanders
      }).catch(() => {});
    },
    reset() { this.query = ''; this.open = false; this.sel = -1; },
  };
}

