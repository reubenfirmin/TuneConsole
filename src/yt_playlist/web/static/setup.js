// Setup Enrichment tab: drag to reorder metadata providers (SortableJS, same as playlist rows),
// toggle to enable/disable. `providers` carries each {name, requires}; a provider must stay after
// the one it requires (AcousticBrainz after MusicBrainz), enforced live in onMove so the DOM never
// reaches an invalid state. Order + enabled flags persist to /setup/enrichment (config only).
function enrichmentTab(providers) {
  const reqs = providers.filter(p => p.requires).map(p => [p.name, p.requires]);
  return {
    _sortable: null,
    destroy() { this._sortable?.destroy(); },
    initSortable() {
      const list = this.$refs.list;
      if (!list || typeof Sortable === 'undefined') return;
      this._sortable?.destroy();
      this._sortable = Sortable.create(list, {
        handle: '.drag-handle',
        draggable: '.provider-card',
        animation: 160,
        ghostClass: 'srow-ghost',
        chosenClass: 'srow-chosen',
        onMove: (e) => this._allows(e),
        onEnd: () => this.persist(),
      });
    },
    // Would the proposed drop keep every provider after the one it requires? Simulate the move on a
    // names array and reject if any constraint inverts.
    _allows(e) {
      const names = [...this.$refs.list.querySelectorAll('.provider-card')].map(el => el.dataset.name);
      const dragged = e.dragged.dataset.name, related = e.related.dataset.name;
      names.splice(names.indexOf(dragged), 1);
      const rel = names.indexOf(related);
      names.splice(e.willInsertAfter ? rel + 1 : rel, 0, dragged);
      return reqs.every(([who, needs]) =>
        !names.includes(needs) || names.indexOf(who) > names.indexOf(needs));
    },
    persist() {
      const order = [...this.$refs.list.querySelectorAll('.provider-card')].map(el => el.dataset.name);
      const enabled = [...this.$refs.list.querySelectorAll('input[name="enabled"]:checked')]
        .map(el => el.value);
      htmx.ajax('POST', '/setup/enrichment', { values: { order, enabled }, swap: 'none' });
    },
  };
}

// Shared provider credential entry; the saved value is never returned to the page.
function providerKey(configured, endpoint, credential = 'key') {
  return {
    saved: configured, editing: !configured, val: '', busy: false, err: '',
    save() {
      const key = (this.val || '').trim();
      if (!key) { this.err = `Enter a ${credential}.`; return; }
      this.busy = true; this.err = '';
      htmx.ajax('POST', endpoint, { values: { key }, swap: 'none' })
        .then(() => {
          this.busy = false; this.saved = true; this.editing = false; this.val = '';
          this.$dispatch('provider-key-saved');
        })
        .catch(() => { this.busy = false; this.err = `Could not save that ${credential}.`; });
    },
  };
}

function localFilenameFormats(formats) {
  return {
    formats, newFormat: '',
    add() {
      const pattern = this.newFormat.trim();
      if (!pattern || this.formats.some(format => format.pattern === pattern)) return;
      this.formats.push({ pattern, enabled: true });
      this.newFormat = '';
    },
    example(pattern) {
      const fields = { artist: 'Trentemøller', title: pattern.includes('{version}') ? 'Moan' : 'Moan (Dub Remix)',
        version: 'Dub Remix', track: '01', disc: '1' };
      return pattern.replace(/\{(artist|title|version|track|disc)\}/g, (_, field) => fields[field]) + '.mp3';
    },
  };
}

function setupHistoryImportInProgress(source) {
  const panel = document.getElementById('setup-import-panel');
  if (document.hidden || !panel?.getClientRects().length) return false;
  return Boolean(panel.querySelector(`#setup-history-${source} [data-history-import-active],
    [data-history-file="${source}"].htmx-request`));
}

function setupLibraryImportVisible() {
  return !document.hidden && Boolean(document.getElementById('spotify-library-import-block')?.getClientRects().length);
}

function setupHistoryImportVisible() {
  return !document.hidden && Boolean(document.getElementById('spotify-import-block')?.getClientRects().length);
}


function setupForm(rows, masterIdx, configured, savedIdentities, initialMessage, hasError = false) {
  // Tabs are pure client state. ?tab= deep-links a tab by name
  // (the home nudge cards use it); anything else lands on Pairing.
  const params = new URLSearchParams(location.search);
  const wanted = params.get('tab');
  const source = params.get('source');
  const deepLinks = ['home', 'browser', 'identities', 'enrichment', 'import', 'local-music'];
  return {
    rows: rows,
    masterIdx: masterIdx,
    configured: configured,
    savedIdentities: savedIdentities,
    tab: hasError ? 'identities' : (deepLinks.includes(wanted) ? wanted : 'home'),
    importSource: ['spotify-library', 'spotify', 'takeout'].includes(source) ? source : '',
    connected: false,
    saving: false, saveQueued: false, saveTask: null, identitySaveError: '',
    removingIdentity: false, identityRemoveError: '', identityMessage: initialMessage || '',
    identityChecks: {}, checkingIds: [], identityChecksLoaded: false, openIdentityHelp: null,
    identityGuideOpen: false,
    pendingCheckIds: [],
    get helpIdentity() {
      return this.rows.find(row => row.id === this.openIdentityHelp && !this.rowChanged(row)) || null;
    },
    get identityDirty() {
      const populated = this.rows.filter(row => row.id || row.label.trim() || row.brand.trim());
      return populated.length !== this.savedIdentities.length || populated.some(row => {
        const saved = this.savedIdentities.find(saved => saved.id === row.id);
        return !saved || row.id !== saved.id || row.label.trim() !== saved.label || row.brand.trim() !== saved.brand
          || (this.rows[this.masterIdx] === row) !== saved.is_master;
      });
    },
    init() {
      const applyBridge = d => {
        if (!d || typeof d.connected !== 'boolean') return;
        const reconnected = !this.connected && !!d.connected;
        this.connected = !!d.connected;
        if (reconnected) this.refreshIdentityChecks();
      };
      this._onBridgeStatus = event => applyBridge(event.detail);
      window.addEventListener('bridge-status', this._onBridgeStatus);
      if (window.playbackStatus?.snapshot) applyBridge(window.playbackStatus.snapshot);
      window.playbackStatus?.start?.();
      this.$watch('tab', tab => {
        if (tab !== 'identities') this.$refs.identityGuide.hidePopover();
        if (tab === 'identities') {
          if (this.identityChecksLoaded) this.refreshIdentityChecks();
          else this.checkIdentities();
        }
      });
      if (this.tab === 'identities') this.$nextTick(() => this.checkIdentities());
      if (!hasError) this.revealDestination();
    },
    destroy() {
      if (this._onBridgeStatus) window.removeEventListener('bridge-status', this._onBridgeStatus);
    },
    revealDestination() {
      const tab = {'#setup-takeout': 'import', '#setup-lastfm': 'enrichment', '#setup-acoustid': 'enrichment'}[location.hash];
      if (!tab) return;
      this.tab = tab;
      if (location.hash === '#setup-takeout') this.importSource = 'takeout';
      this.$nextTick(() => {
        const destination = document.getElementById(location.hash.slice(1));
        destination?.focus({preventScroll: true});
        destination?.scrollIntoView({behavior: 'smooth', block: 'start'});
      });
    },
    toggleIdentityGuide() {
      if (this.$refs.identityGuide.matches(':popover-open')) this.$refs.identityGuide.hidePopover();
      else this.showIdentityGuide();
    },
    showIdentityGuide() {
      this.$refs.identityGuide.showPopover({ source: this.$refs.identityGuideButton });
      this.positionIdentityGuide();
    },
    positionIdentityGuide() {
      const guide = this.$refs.identityGuide;
      if (!guide.matches(':popover-open')) return;
      guide.style.cssText = '';
      if (innerWidth <= 600) return;
      const card = this.$refs.identityCard.getBoundingClientRect();
      const gap = 16, width = guide.offsetWidth;
      const fitsBeside = card.right + gap + width <= innerWidth - gap;
      const left = fitsBeside ? card.right + gap : Math.min(card.right - width, innerWidth - width - gap);
      const spaceAbove = card.top - gap * 2, spaceBelow = innerHeight - card.bottom - gap * 2;
      const below = spaceBelow >= spaceAbove;
      // Keep the panel outside the editable card, even in short windows.
      const top = fitsBeside ? Math.max(gap, Math.min(card.top, innerHeight - guide.offsetHeight - gap))
        : below ? card.bottom + gap : gap;
      const height = fitsBeside ? innerHeight - top - gap : Math.max(120, below ? spaceBelow : spaceAbove);
      guide.style.left = Math.max(gap, left) + 'px';
      guide.style.top = top + 'px';
      guide.style.bottom = 'auto';
      guide.style.maxHeight = height + 'px';
    },
    saveIdentityOnBlur(row, event) {
      // Finish a new row's account fields before saving its immutable account identity.
      if (!row.id && event.target.name === 'label' && event.relatedTarget?.name === 'brand_account_id'
          && event.currentTarget.contains(event.relatedTarget)) return;
      this.saveIdentities();
    },
    saveIdentities() {
      if (this.removingIdentity) return Promise.resolve();
      this.saveQueued = true;
      if (this.saving) return this.saveTask;
      this.saveTask = this.persistIdentities();
      return this.saveTask;
    },
    async persistIdentities() {
      this.saving = true;
      const changedIds = new Set();
      try {
        while (this.saveQueued) {
          this.saveQueued = false;
          if (!this.identityDirty) continue;
          try {
            const submitted = this.rows.map(row => ({ row, label: row.label.trim(), brand: row.brand.trim() }));
            const body = new URLSearchParams({ master: String(this.masterIdx) });
            for (const item of submitted) {
              body.append('identity_id', item.row.id || '');
              body.append('label', item.label);
              body.append('brand_account_id', item.brand);
            }
            const response = await fetch('/setup?tab=identities', { method: 'POST', body, keepalive: true,
              headers: { Accept: 'application/json' } });
            const result = await response.json().catch(() => ({}));
            if (!response.ok) throw new Error(result.error || 'Could not save these changes. Edit the field to try again.');
            for (const item of submitted) {
              const saved = result.identities.find(saved => saved.label === item.label);
              if (!saved) continue; // an empty draft is kept locally until it has a label
              const previous = this.savedIdentities.find(previous => previous.id === saved.id);
              if (!previous || previous.brand !== saved.brand) changedIds.add(saved.id);
              item.row.id = saved.id;
            }
            this.savedIdentities = result.identities;
            this.configured = true;
            this.identitySaveError = '';
            this.identityMessage = '';
            this.$dispatch('auth-checked', { labels: result.auth_labels });
          } catch (error) {
            this.identitySaveError = error.message || 'Could not save these changes. Edit the field to try again.';
          }
        }
      } finally {
        this.saving = false;
        for (const id of changedIds) this.checkIdentities(id);
      }
    },
    dropRow(i) {
      this.rows.splice(i, 1);
      if (this.masterIdx === i) this.masterIdx = 0;
      else if (this.masterIdx > i) this.masterIdx--;
    },
    async removeIdentity(i) {
      if (this.removingIdentity) return;
      this.removingIdentity = true;
      this.identityRemoveError = '';
      try {
        // A field's change event may start a save just before this click. Finish it first.
        if (this.saving) await this.saveTask;
        const row = this.rows[i];
        if (!row.id) { this.dropRow(i); return; }
        const response = await fetch(`/setup/identities/${row.id}/remove`, { method: 'POST' });
        const result = await response.json();
        if (!response.ok) throw new Error(result.detail || 'Could not remove this identity. Try again.');
        this.savedIdentities = this.savedIdentities.filter(saved => saved.id !== row.id)
          .map(saved => ({ ...saved, is_master: saved.id === result.main_identity_id }));
        this.dropRow(i);
        delete this.identityChecks[row.id];
        this.openIdentityHelp = null;
        this.identityMessage = result.message;
        this.identitySaveError = '';
        this.$dispatch('auth-checked', { labels: result.auth_labels });
        const url = new URL(location.href);
        url.searchParams.set('tab', 'identities');
        url.searchParams.set('flash', result.message);
        history.replaceState(null, '', url);
      } catch (error) {
        this.identityRemoveError = error.message || 'Could not remove this identity. Try again.';
      } finally {
        this.removingIdentity = false;
        this.flushIdentityChecks();
      }
    },
    rowChanged(row) {
      const saved = this.savedIdentities.find(saved => saved.id === row.id);
      return !saved || row.label.trim() !== saved.label || row.brand.trim() !== saved.brand;
    },
    authState(row) {
      if (this.rowChanged(row)) return 'unknown';
      if (this.checkingIds.includes(row.id)) return 'checking';
      return this.identityChecks[row.id]?.state || 'unknown';
    },
    authLabel(row) {
      const name = row.label || 'Identity';
      if (this.rowChanged(row)) return `${name}: authentication updates after editing`;
      if (this.checkingIds.includes(row.id)) return `${name}: checking authentication`;
      const check = this.identityChecks[row.id];
      if (check?.state === 'valid') return `${name}: authenticated`;
      return `${name}: ${check?.heading || 'Not checked'}. Show connection help.`;
    },
    showIdentityStatus(row) {
      const check = this.identityChecks[row.id];
      if (check?.state === 'valid') return;
      this.openIdentityHelp = this.openIdentityHelp === row.id ? null : row.id;
    },
    refreshIdentityChecks() {
      if (this.tab !== 'identities' || document.hidden || this.saving || this.removingIdentity) return;
      for (const row of this.rows) {
        const check = this.identityChecks[row.id];
        if (check && check.state !== 'valid' && !this.rowChanged(row) && !this.checkingIds.includes(row.id)) {
          this.checkIdentities(row.id);
        }
      }
    },
    checkIdentities(identityId = null) {
      const ids = this.savedIdentities.filter(saved => identityId === null || saved.id === identityId).map(saved => saved.id);
      this.pendingCheckIds = [...new Set([...this.pendingCheckIds, ...ids])];
      return this.flushIdentityChecks();
    },
    async flushIdentityChecks() {
      if (this.checkingIds.length || this.removingIdentity) return;
      const ids = this.pendingCheckIds.filter(id => this.savedIdentities.some(saved => saved.id === id));
      this.pendingCheckIds = [];
      if (!ids.length) return;
      const identityId = ids.length === 1 ? ids[0] : null;
      const definitions = this.savedIdentities.map(saved => ({ ...saved }));
      this.checkingIds = ids;
      try {
        const response = await fetch('/setup/identities/check' + (identityId === null ? '' : `?identity_id=${identityId}`));
        if (!response.ok) throw new Error('check failed');
        const result = await response.json();
        for (const check of result.checks) {
          const before = definitions.find(saved => saved.id === check.identity_id);
          if (before && this.savedIdentities.some(saved => saved.id === check.identity_id && saved.brand === before.brand)) {
            this.identityChecks[check.identity_id] = check;
          }
        }
        if (this.identityChecks[this.openIdentityHelp]?.state === 'valid') this.openIdentityHelp = null;
        this.$dispatch('auth-checked', { labels: result.auth_labels });
        this.identityChecksLoaded = true;
      } catch (_) {
        for (const id of ids) this.identityChecks[id] = { state: 'unverified', heading: 'Could not check authentication',
          message: 'The connection check was interrupted. TuneConsole checks automatically when you return to this page.' };
      } finally {
        this.checkingIds = [];
        if (this.pendingCheckIds.length) this.flushIdentityChecks();
      }
    },
  };
}
