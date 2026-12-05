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

