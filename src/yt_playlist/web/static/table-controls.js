/* Shared static-row table sorting and cleanup overlap sorting. */
function tcSortDirection(currentKey, currentDir, key) {
  return currentKey === key ? (currentDir === 1 ? 'ascending' : 'descending') : null;
}
function tcSortIndicator(currentKey, currentDir, key) {
  const direction = tcSortDirection(currentKey, currentDir, key);
  return direction ? 'is-' + direction : '';
}
function tcSortRows(container, rows, compare) {
  const frag = document.createDocumentFragment();
  rows.slice().sort(compare).forEach(r => frag.appendChild(r));
  container.appendChild(frag);
}
function rowSort(pid, editRevision = '') {
  // Generic click-to-sort for static-row tables; reorders <tr class="srow"> by data-<key>.
  // Playlist editing modals live in playlist-modals.js (loaded only on /playlist/ routes).
  const base = {
    pid: pid, editRevision, key: '', dir: 1,
    sortBy(k) {
      if (this.key === k) { this.dir = -this.dir; } else { this.key = k; this.dir = 1; }
      const tb = this.$refs.body || this.$el.closest('table')?.tBodies[0];
      if (!tb) return;
      tcSortRows(tb, Array.from(tb.querySelectorAll('tr.srow')), (x, y) => {
        const a = x.dataset[k] || '', b = y.dataset[k] || '';
        const na = parseFloat(a), nb = parseFloat(b);
        const numeric = a !== '' && b !== '' && !isNaN(na) && !isNaN(nb);
        return (numeric ? na - nb : a.localeCompare(b)) * this.dir;
      });
      // A manual drag-reorder only makes sense in the playlist's TRUE order.
      if (this._sortable) this._sortable.option('disabled', this.selecting || this.key !== '');
    },
    ind(k) { return tcSortIndicator(this.key, this.dir, k); },
  };
  if (typeof window.tcPlaylistRowControls === 'function') {
    const playlist = window.tcPlaylistRowControls(pid, editRevision);
    Object.defineProperties(base, Object.getOwnPropertyDescriptors(playlist));
  }
  return base;
}
function overlapSort() {
  // Client-side sort of the overlaps table by reordering the per-row <tbody> nodes
  // (which preserves each row's Alpine state, pie menu, hide animation, etc.).
  return {
    key: 'shared', dir: -1,   // default: most-overlapping first
    tail: 0, tailMax: 0, _below: [], confirmOpen: false,
    start() { this.apply(); },
    sortBy(k) {
      if (this.key === k) { this.dir = -this.dir; }
      else { this.key = k; this.dir = (k === 'shared') ? -1 : 1; }
      this.apply();
    },
    apply() {
      const tbl = this.$refs.tbl;
      if (!tbl) return;
      tcSortRows(tbl, Array.from(tbl.querySelectorAll('tbody.ov-row')), (x, y) => {
        if (this.key === 'shared') return (+x.dataset.shared - +y.dataset.shared) * this.dir;
        return (x.dataset[this.key] || '').localeCompare(y.dataset[this.key] || '') * this.dir;
      });
    },
    // Anchored to a TABLE ROW (not the scroll position): hide this row + every row after it
    // in the current sort order. The control lives on each row, so the cut point is a row.
    dismissFromRow(rowEl) {
      const tbl = this.$refs.tbl;
      if (!tbl || !rowEl) return;
      const rows = Array.from(tbl.querySelectorAll('tbody.ov-row')).filter(r => r.style.display !== 'none');
      const idx = rows.indexOf(rowEl);
      if (idx < 0) return;
      this._below = rows.slice(idx);
      this.tail = this._below.length;
      this.tailMax = this._below.reduce((m, r) => Math.max(m, +r.dataset.shared), 0);
      this.confirmOpen = true;
    },
    // the "hide this + all below" pairs, for the confirm modal's htmx post (see cleanup.html)
    pairsJson() { return JSON.stringify(this._below.map(r => [r.dataset.ay, r.dataset.by])); },
    ind(k) { return tcSortIndicator(this.key, this.dir, k); },
  };
}
