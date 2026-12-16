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
      const tb = this.$refs.body || this.$el.closest('table')?.tBodies[0] || this.$root?.querySelector('tbody');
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
  // Client-side sort and row bounding of the overlaps table using one shared pie menu.
  return {
    key: 'shared', dir: -1,   // default: most-overlapping first
    limit: 100, hiddenCount: 0,
    tail: 0, tailMax: 0, _below: [], confirmOpen: false,
    menuOpen: false, mx: 0, my: 0,
    activeRow: null, activeBtn: null, activeAy: '', activeBy: '', activeATitle: '', activeBTitle: '',
    start() { this.apply(); },
    sortBy(k) {
      this.closeMenu();
      if (this.key === k) { this.dir = -this.dir; }
      else { this.key = k; this.dir = (k === 'shared') ? -1 : 1; }
      this.apply();
    },
    apply() {
      const tbl = this.$refs.tbl;
      if (!tbl) return;
      const sorted = Array.from(tbl.querySelectorAll('tbody.ov-row')).sort((x, y) => {
        if (this.key === 'shared') return (+x.dataset.shared - +y.dataset.shared) * this.dir;
        return (x.dataset[this.key] || '').localeCompare(y.dataset[this.key] || '') * this.dir;
      });
      const frag = document.createDocumentFragment();
      sorted.forEach((r, idx) => {
        r.hidden = idx >= this.limit;
        frag.appendChild(r);
      });
      tbl.appendChild(frag);
      this.hiddenCount = Math.max(0, sorted.length - this.limit);
    },
    showMore() {
      this.limit += 100;
      this.apply();
    },
    onTableClick(e) {
      const btn = e.target.closest('button.kebab');
      if (!btn) return;
      e.stopPropagation();
      if (this.menuOpen && this.activeBtn === btn) {
        this.closeMenu();
        return;
      }
      const row = btn.closest('tbody.ov-row');
      const wrap = btn.closest('.pie-wrap');
      if (!row || !wrap) return;
      if (this.activeBtn) this.activeBtn.setAttribute('aria-expanded', 'false');
      const wr = wrap.getBoundingClientRect();
      const hr = this.$el.getBoundingClientRect();
      this.mx = (wr.left - hr.left) + (wr.width / 2);
      this.my = (wr.top - hr.top) + (wr.height / 2);
      this.activeRow = row;
      this.activeBtn = btn;
      this.activeAy = row.dataset.ay || '';
      this.activeBy = row.dataset.by || '';
      this.activeATitle = row.dataset.aTitle || '';
      this.activeBTitle = row.dataset.bTitle || '';
      btn.setAttribute('aria-expanded', 'true');
      this.menuOpen = true;
    },
    closeMenu() {
      this.menuOpen = false;
      if (this.activeBtn) this.activeBtn.setAttribute('aria-expanded', 'false');
      this.activeBtn = null;
      this.activeRow = null;
    },
    // Anchored to a TABLE ROW (not the scroll position): hide this row + every row after it
    // in the current sort order. The control lives on each row, so the cut point is a row.
    dismissFromRow(rowEl) {
      this.closeMenu();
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
