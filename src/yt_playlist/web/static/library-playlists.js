function playlistsTab(rows, actionResult = null, remember = true) {
  // Remember the particular row, since New playlists repeats rows from the library below.
  let lastPickedRow = null;
  const unresolved = actionResult?.status !== 'complete';
  const retainedIds = unresolved ? actionResult?.source_ids ||
    (actionResult?.items || []).filter(item => item.status === 'failed').map(item => item.id) : [];
  const retained = new Set(retainedIds || []);
  return {
    rows, activityScale: 0,
    sel: Object.fromEntries(rows.filter(row => retained.has(row.id)).map(row => [row.id, true])),
    sortKey: 'title', sortDir: 1, split: false, busy: false,
    promoteBusy: false, promoteStatus: '',
    groupModal: false, groupName: '', collapsed: { New: false, Generated: true },
    init() {
      this.refreshActivityScale();
      // Alpine watches nested row changes too, including live listen-count updates.
      this.$watch('rows', () => this.refreshActivityScale());
      if (!remember) return;
      // remember view preferences across reloads (the tab reloads after group/delete)
      try {
        this.split = localStorage.getItem('pl.split') === '1';
        this.sortKey = localStorage.getItem('pl.sortKey') || 'title';
        this.sortDir = +localStorage.getItem('pl.sortDir') || 1;
        const savedCollapsed = JSON.parse(localStorage.getItem('pl.collapsed') || '{}');
        this.collapsed = { New: false, Generated: true,
          ...(savedCollapsed && typeof savedCollapsed === 'object' ? savedCollapsed : {}) };
      } catch (e) {}
      try {
        const pending = JSON.parse(sessionStorage.getItem('pl.promoteReview') || 'null');
        sessionStorage.removeItem('pl.promoteReview');
        if (Array.isArray(pending)) {
          const remaining = this.rows.filter(row => row.is_generated && pending.includes(row.id));
          if (remaining.length) {
            remaining.forEach(row => { this.sel[row.id] = true; });
            this.promoteStatus = 'Review the selected playlists before trying again.';
          }
        }
      } catch (e) {}
      // Both sections share the same expanded slot; older preferences may have both open.
      if (!this.collapsed.New && !this.collapsed.Generated && this.newRows().length) {
        this.collapsed.Generated = true;
      }
      this.$watch('split', v => { try { localStorage.setItem('pl.split', v ? '1' : '0'); } catch (e) {} });
      this.$watch('sortKey', v => { try { localStorage.setItem('pl.sortKey', v); } catch (e) {} });
      this.$watch('sortDir', v => { try { localStorage.setItem('pl.sortDir', v); } catch (e) {} });
    },
    selected() { return this.rows.filter(r => this.sel[r.id]); },
    selectedGenerated() { return this.selected().filter(r => r.is_generated); },
    saveRecoverySelection(event) {
      const state = event.detail?.state;
      if (!state) return;
      state.playlists = this.selected().map(row => row.id);
      state.playlistResultId = actionResult?.result_id;
      if (this.copyModal) state.playlistCopy = {ids: this.copyIds, name: this.copyName};
      if (this.copyIntoModal) state.playlistCopyInto = {ids: this.copyIds,
        target: this.copyIntoTarget, status: this.copyIntoStatus};
    },
    restoreRecoverySelection(event) {
      const state = event.detail?.state;
      // A newly returned result owns its retained selections. Do not restore
      // the pre-submit batch over its confirmed per-item outcomes.
      if (actionResult && actionResult.result_id !== state?.playlistResultId) return;
      const ids = state?.playlists;
      if (!Array.isArray(ids)) return;
      const selected = new Set(ids);
      this.sel = Object.fromEntries(this.rows.filter(row => selected.has(row.id)).map(row => [row.id, true]));
      if (state.playlistCopy) {
        this.copyIds = state.playlistCopy.ids.filter(id => this.rows.some(row => row.id === id));
        this.copyName = state.playlistCopy.name;
        this.copyModal = this.copyIds.length > 0;
      }
      if (state.playlistCopyInto) {
        const saved = state.playlistCopyInto;
        this.copyIds = saved.ids.filter(id => this.rows.some(row => row.id === id));
        this.copyIntoTarget = this.intoTargets().some(row => String(row.id) === String(saved.target)) ? saved.target : '';
        this.copyIntoStatus = saved.status;
        this.copyIntoModal = this.copyIds.length > 0;
      }
    },
    count() { return this.selected().length; },
    toggle(id) { this.sel[id] = !this.sel[id]; },
    // checkbox (or its cell) clicked: shift extends the anchor row's state across the visible range
    rowCheck(r, ev) {
      const row = ev?.currentTarget.closest('tr');
      if (ev?.shiftKey && lastPickedRow && lastPickedRow !== row) {
        const visible = [...this.$root.querySelectorAll('tr[data-playlist-id]')]
          .filter(el => el.getClientRects().length);
        const i = visible.indexOf(lastPickedRow), j = visible.indexOf(row);
        if (i !== -1 && j !== -1) {
          const on = !!this.sel[lastPickedRow.dataset.playlistId];
          visible.slice(Math.min(i, j), Math.max(i, j) + 1)
            .forEach(el => { this.sel[el.dataset.playlistId] = on; });
          lastPickedRow = row;
          return;
        }
      }
      this.toggle(r.id);
      lastPickedRow = row;
    },
    sortBy(key) {
      if (this.sortKey === key) { this.sortDir = -this.sortDir; }
      else { this.sortKey = key; this.sortDir = ['count', 'listens', 'last'].includes(key) ? -1 : 1; }
    },
    ind(key) { return this.sortKey === key ? (this.sortDir === 1 ? 'is-ascending' : 'is-descending') : ''; },
    refreshActivityScale() {
      const max = this.rows.reduce((value, row) => Math.max(value, row.listens || 0), 0);
      this.activityScale = Math.log1p(max);
    },
    activity(r) {
      return r.listens && this.activityScale ? Math.log1p(r.listens) / this.activityScale : 0;
    },
    activityLabel(r) {
      const n = r.listens || 0;
      return n.toLocaleString() + ' playlist listening session' + (n === 1 ? '' : 's') + ' (partial listens count)';
    },
    cmp(a, b) {
      const k = this.sortKey, numeric = (k === 'count' || k === 'listens' || k === 'last');
      const r = numeric ? ((a[k] || 0) - (b[k] || 0))
                        : String(a[k] || '').localeCompare(String(b[k] || ''));
      return (r ? r * this.sortDir : a.title.localeCompare(b.title));   // stable tiebreak by title
    },
    sorted() { return [...this.rows].sort((a, b) => this.cmp(a, b)); },
    toggleSection(name) {
      this.collapsed[name] = !this.collapsed[name];
      if (!this.collapsed[name]) this.collapsed[name === 'New' ? 'Generated' : 'New'] = true;
      try { localStorage.setItem('pl.collapsed', JSON.stringify(this.collapsed)); } catch (e) {}
    },
    newRows() {
      return this.rows.filter(r => r.is_new)
        .sort((a, b) => b.created - a.created || b.id - a.id);
    },
    // "Generated" is pinned into its own card above the table (see template), never in the sections.
    // Always newest-first by creation time (independent of the main table's column sort).
    genRows() {
      return this.rows.filter(r => r.is_generated)
        .sort((a, b) => (b.generated_created ?? b.created ?? 0) - (a.generated_created ?? a.created ?? 0)
          || b.id - a.id);
    },
    async promoteSelected() {
      if (this.promoteBusy) return;
      const ids = this.selectedGenerated().map(row => row.id);
      if (!ids.length) return;
      this.promoteBusy = true;
      this.promoteStatus = '';
      try {
        for (const id of ids) {
          const response = await fetch('/playlist/' + id + '/promote', {
            method: 'POST', headers: { 'HX-Request': 'true' },
          });
          if (!response.ok) throw new Error('Promotion was not confirmed');
        }
      } catch (error) {
        // A lost response may have followed a successful write. Reload current state;
        // keep only playlists that still need promotion selected for review.
        try { sessionStorage.setItem('pl.promoteReview', JSON.stringify(ids)); } catch (e) {}
      }
      location.replace(location.href);
    },
    sections() {
      // the main table holds everything EXCEPT Generated; split partitions by group (Ungrouped last)
      const rest = this.sorted().filter(r => !r.is_generated);
      if (!this.split) return [{ name: '', rows: rest }];
      const m = {};
      rest.forEach(r => { const g = r.group || 'Ungrouped'; (m[g] = m[g] || []).push(r); });
      return Object.keys(m)
        .sort((a, b) => a === 'Ungrouped' ? 1 : b === 'Ungrouped' ? -1 : a.localeCompare(b))
        .map(n => ({ name: n, rows: m[n] }));
    },
    selectAll(on) { this.rows.forEach(r => { this.sel[r.id] = on; }); },
    fmtLast(ts) {
      if (!ts) return '-';
      const days = Math.floor((Date.now() / 1000 - ts) / 86400);
      if (days <= 0) return 'today';
      if (days === 1) return 'yesterday';
      if (days < 30) return days + 'd ago';
      if (days < 365) return Math.floor(days / 30) + 'mo ago';
      return Math.floor(days / 365) + 'y ago';
    },
    merge() {
      if (this.count() < 2) return;
      location.href = '/merge?ids=' + this.selected().map(r => r.id).join(',') + '&return=/playlists';
    },
    copyModal: false, copyName: '', copyIds: [],
    openCopy() {
      const sel = this.selected();
      if (!sel.length) return;
      this.copyIds = sel.map(r => r.id);
      // single -> "Title (copy)"; multiple -> combine-to-new, prefilled with the joined names
      this.copyName = unresolved && actionResult?.operation === 'copy' &&
        this.copyIds.length === retained.size && this.copyIds.every(id => retained.has(id))
        ? actionResult.copy_name ?? ''
        : sel.length === 1 ? sel[0].title + ' (copy)' : sel.map(r => r.title).join(' + ');
      this.copyModal = true;
    },
    copyIntoModal: false, copyIntoTarget: '', copyIntoBusy: false, copyIntoStatus: '',
    openCopyInto() {
      const sel = this.selected();
      if (!sel.length) return;
      this.copyIds = sel.map(r => r.id);
      this.copyIntoTarget = '';
      this.copyIntoStatus = '';
      this.copyIntoModal = true;
    },
    // destinations for "Copy into…": every playlist except the selected sources, by title
    intoTargets() {
      const src = new Set(this.copyIds);
      return [...this.rows].filter(r => !src.has(r.id))
        .sort((a, b) => a.title.localeCompare(b.title));
    },
    openGroup() { if (this.count()) { this.groupName = ''; this.groupModal = true; } },
    // Modal actions share HTMX's recovery owner and take values from this component.
    copy() { htmx.ajax('POST', '/playlists/copy', { values: { ids: this.copyIds.join(','), name: this.copyName } }).catch(() => {}); },
    async copyInto(source) {
      if (this.copyIntoBusy) return;
      this.copyIntoBusy = true; this.copyIntoStatus = '';
      try {
        await htmx.ajax('POST', '/playlists/copy-into', {source,
          values: { ids: this.copyIds.join(','), target: this.copyIntoTarget }, swap: 'none'});
      } catch (error) { /* The action's request event retains its status. */ }
      finally { this.copyIntoBusy = false; }
    },
    group() { htmx.ajax('POST', '/playlists/group', { values: { ids: this.selected().map(r => r.id).join(','), name: this.groupName } }); },
    // The local queue is fast. The row disappears on refresh while YouTube runs in the background.
    remove() {
      if (this.busy) return;
      this.busy = true;
      htmx.ajax('POST', '/playlists/delete', { values: { ids: this.selected().map(r => r.id).join(',') } })
        .catch(() => { this.busy = false; });
    },
  };
}
function moveTab(fromId, toId, rows) {
  return {
    from: fromId, to: toId, rows, sel: {}, lastChecked: null,
    busy: false, progress: '', error: '',
    init() {
      this.$watch('from', () => { this.sel = {}; this.lastChecked = null; });
    },
    visibleIds() { return this.rows.filter(r => r.account_id === this.from).map(r => r.id); },
    selectedIds() { return this.visibleIds().filter(id => this.sel[id]); },
    count() { return this.selectedIds().length; },
    allSelected() { return this.visibleIds().length > 0 && this.count() === this.visibleIds().length; },
    canMove() { return this.from != null && this.to != null && this.from !== this.to; },
    selectAll(on) {
      if (this.busy) return;
      this.sel = on ? Object.fromEntries(this.visibleIds().map(id => [id, true])) : {};
      this.lastChecked = null;
    },
    rowCheck(id, event) {
      if (this.busy) return;
      const on = !this.sel[id], ids = this.visibleIds();
      const start = ids.indexOf(this.lastChecked), end = ids.indexOf(id);
      if (event.shiftKey && start >= 0 && end >= 0) {
        ids.slice(Math.min(start, end), Math.max(start, end) + 1).forEach(pid => { this.sel[pid] = on; });
      } else {
        this.sel[id] = on;
      }
      this.lastChecked = id;
    },
    async transfer(copyOnly) {
      if (this.busy || !this.canMove() || !this.count()) return;
      const ids = this.selectedIds();
      this.busy = true;
      this.error = '';
      this.progress = `${copyOnly ? 'Copying' : 'Moving'} ${ids.length} playlist${ids.length === 1 ? '' : 's'}…`;
      try {
        await htmx.ajax('POST', '/move/bulk', {
          target: '#move-panel', swap: 'outerHTML',
          values: { ids: ids.join(','), source_identity: this.from,
            target_identity: this.to, copy_only: copyOnly ? '1' : '' },
        });
      } catch (_) {
        this.error = 'The transfer was interrupted. Check both identities before retrying; some playlists may have been copied or moved.';
      } finally {
        this.busy = false;
      }
    },
  };
}
function titleEditor(pid) {
  // The heading and editor share the exact saved name, including any suffixes.
  return {
    pid: pid, editing: false, draft: '', status: '',
    saveRecovery(state) {
      if (state && this.editing) state.playlistTitle = {pid: this.pid, draft: this.draft, status: this.status};
    },
    restoreRecovery(state) {
      if (state?.playlistTitle?.pid !== this.pid) return;
      this.draft = state.playlistTitle.draft;
      this.editing = this.draft !== this.originalTitle();
      this.status = this.editing ? state.playlistTitle.status : '';
    },
    originalTitle() { return this.$root.dataset.title ?? this.$refs.h1.textContent.trim(); },
    start() {
      this.draft = this.originalTitle();
      this.status = '';
      this.editing = true;
      this.$nextTick(() => { this.$refs.inp.focus(); this.$refs.inp.select(); });
    },
  };
}
