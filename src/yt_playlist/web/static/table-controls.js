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
  // Generic click-to-sort for a static-row table; reorders <tr class="srow"> by data-<key>.
  // Numeric when both values parse as numbers, else locale string compare.
  // Also hosts playlist editing dialogs, invoked by the shared song menu.
  let alternateRequest = null;
  let alternateDurationRequest = null;
  let sourceRequest = null;
  return {
    pid: pid, editRevision, key: '', dir: 1,
    selecting: false, selectedRows: {},
    _sortable: null,
    destroy() { this.closeAlternates(); this.closeSource(); this._sortable?.destroy(); },
    beginSelection() {
      this.selectedRows = {};
      this.selecting = true;
      this._sortable?.option('disabled', true);
    },
    cancelSelection() {
      this.selecting = false;
      this.selectedRows = {};
      this._sortable?.option('disabled', this.key !== '');
    },
    selectTrack(index, checked) {
      this.selectedRows = {...this.selectedRows, [index]: checked};
    },
    get selectedCount() { return Object.values(this.selectedRows).filter(Boolean).length; },
    selectedTracks() {
      return Array.from(this.$refs.body.querySelectorAll('tr.srow'))
        .filter(row => this.selectedRows[row.dataset.playlistIndex])
        .map(row => ({recording_id: Number(row.dataset.recordingId) || null,
          video_id: row.dataset.vid || null, local_id: row.dataset.localId || null}));
    },
    runSelectedCommands() {
      const tracks = this.selectedTracks();
      if (tracks.length) this.$dispatch('command-run-open', {tracks});
    },
    // alternate-versions modal
    altOpen: false, altLoading: false, altAdding: false, altTitle: '', altVid: '', altStatus: '', altHasResults: false,
    placementStatus: '',
    saveRecovery(state) {
      if (!state) return;
      const results = document.querySelector('#alt-results');
      state.playlistEdits = {pid: this.pid, placement: this.placementStatus,
        remove: this.rmOpen ? {vid: this.rmVid, occurrence: this.rmOccurrence, title: this.rmTitle, status: this.rmErr} : null,
        alternate: this.altOpen ? {vid: this.altVid, title: this.altTitle, status: this.altStatus,
          html: results?.innerHTML || '',
          checked: Array.from(results?.querySelectorAll('input[name="track"]:checked') || [], input => input.dataset.videoId)} : null};
    },
    restoreRecovery(state) {
      const saved = state?.playlistEdits;
      if (saved?.pid !== this.pid) return;
      const exists = (vid, occurrence) => !!this.$refs.body.querySelector(occurrence
        ? `tr.srow[data-occurrence="${occurrence}"]` : `tr.srow[data-vid="${CSS.escape(vid)}"]`);
      this.placementStatus = saved.placement;
      if (saved.remove && exists(saved.remove.vid, saved.remove.occurrence)) {
        this.rmVid = saved.remove.vid; this.rmOccurrence = saved.remove.occurrence; this.rmTitle = saved.remove.title;
        this.rmErr = saved.remove.status; this.rmOpen = true;
      }
      if (saved.alternate && exists(saved.alternate.vid)) {
        const alternate = saved.alternate, results = document.querySelector('#alt-results');
        this.altVid = alternate.vid; this.altTitle = alternate.title;
        this.altStatus = alternate.status; this.altOpen = true;
        results.innerHTML = alternate.html;
        const checked = new Set(alternate.checked);
        for (const input of results.querySelectorAll('input[name="track"]')) input.checked = checked.has(input.dataset.videoId);
        // Alpine stamps the teleported dialog after the page's HTMX scan.
        // Rebind its submit control as well as the restored result inputs.
        this.$nextTick(() => htmx.process(results.closest('[role="dialog"]')));
        this.altHasResults = !!results.querySelector('input[name="track"]');
        this.fillAlternateDurations(results);
      }
    },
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
      // A manual drag-reorder only makes sense in the playlist's TRUE order. Once a column sort is
      // applied, the on-screen order isn't canonical, so persisting a single drag would scramble the
      // real order. Disable dragging until the view is reloaded back to the default order.
      if (this._sortable) this._sortable.option('disabled', this.selecting || this.key !== '');
    },
    ind(k) { return tcSortIndicator(this.key, this.dir, k); },


    // Only a successful read replaces results. Failed refreshes retain checked
    // versions, and an explicit retry owns a fresh bounded request.
    async findAlternates(vid, title) {
      if (this.altAdding) return;
      alternateRequest?.abort();
      alternateDurationRequest?.abort();
      const controller = new AbortController();
      alternateRequest = controller;
      const results = document.querySelector('#alt-results');
      if (this.altVid !== vid) {
        results?.replaceChildren();
        this.altHasResults = false;
      }
      this.altVid = vid; this.altTitle = title; this.altStatus = '';
      this.altOpen = true; this.altLoading = true;
      const current = () => alternateRequest === controller && this.altOpen;
      const cancel = () => controller.abort();
      const timer = setTimeout(cancel, 20000);
      window.addEventListener('pagehide', cancel, {once: true});
      window.addEventListener('app-page-leaving', cancel, {once: true});
      try {
        const response = await fetch(`/playlist/${this.pid}/alternates?video_id=${encodeURIComponent(vid)}`,
          {signal: controller.signal});
        const body = await response.text();
        controller.signal.throwIfAborted();
        if (!current()) return;
        if (response.status === 422) {
          const messages = {
            playlist_missing: 'Playlist no longer exists',
            playlist_song_missing: 'This song is no longer in the playlist.',
            playlist_account_disconnected: "That playlist's account isn't connected."
          };
          const code = JSON.parse(body).validation;
          this.altStatus = Object.hasOwn(messages, code) ? messages[code] : 'Search not completed. Try again.';
          return;
        }
        if (!response.ok || response.headers.get('X-Alternate-Results') !== 'true') throw new Error('Alternate read unavailable');
        const fragment = document.createElement('template');
        fragment.innerHTML = body;
        const content = fragment.content.querySelector('[data-alternate-source]');
        if (!content || content.dataset.alternateSource !== vid) throw new Error('Alternate receipt unavailable');
        const selected = new Set(Array.from(results.querySelectorAll('input[name="track"]:checked'), input => input.dataset.videoId));
        for (const input of content.querySelectorAll('input[name="track"]')) input.checked = selected.has(input.dataset.videoId);
        results.replaceChildren(content);
        htmx.process(results);
        this.altHasResults = !!results.querySelector('input[name="track"]');
        this.fillAlternateDurations(results);
      } catch (error) {
        if (current()) {
          console.debug('[Alternate versions] read unavailable', error);
          this.altStatus = 'Search not completed. Try again.';
        }
      } finally {
        clearTimeout(timer);
        window.removeEventListener('pagehide', cancel);
        window.removeEventListener('app-page-leaving', cancel);
        if (alternateRequest === controller) {
          alternateRequest = null;
          this.altLoading = false;
        }
      }
    },
    closeAlternates() {
      this.altOpen = false; this.altLoading = false;
      alternateRequest?.abort(); alternateRequest = null;
      alternateDurationRequest?.abort(); alternateDurationRequest = null;
    },
    async fillAlternateDurations(results) {
      alternateDurationRequest?.abort();
      const pending = Array.from(results.querySelectorAll('input[name="track"]'))
        .filter(input => !JSON.parse(input.value).duration);
      if (!pending.length) return;
      const controller = new AbortController(), vid = this.altVid;
      alternateDurationRequest = controller;
      const current = () => alternateDurationRequest === controller && this.altOpen &&
        this.altVid === vid && results.isConnected && !controller.signal.aborted;
      const cancel = () => controller.abort();
      const timer = setTimeout(cancel, 20000);
      window.addEventListener('pagehide', cancel, {once: true});
      window.addEventListener('app-page-leaving', cancel, {once: true});
      const fill = async () => {
        while (pending.length && current()) {
          const input = pending.shift(), track = JSON.parse(input.value);
          try {
            const response = await fetch(`/playlist/${this.pid}/alternates/duration?video_id=${encodeURIComponent(track.videoId)}`,
              {signal: controller.signal});
            if (!response.ok) continue;
            const data = await response.json();
            if (!current() || !input.isConnected) return;
            if (data.video_id !== track.videoId || !Number.isInteger(data.duration) || data.duration <= 0) continue;
            const value = JSON.stringify({...track, duration: data.duration});
            input.value = value;
            input.setAttribute('value', value);
            input.closest('.alt-row').querySelector('.alt-dur').textContent =
              `${Math.floor(data.duration / 60)}:${String(data.duration % 60).padStart(2, '0')}`;
          } catch (error) {
            if (current()) console.debug('[Alternate versions] duration unavailable', error);
          }
        }
      };
      try {
        await Promise.all(Array.from({length: Math.min(3, pending.length)}, fill));
      } finally {
        clearTimeout(timer);
        window.removeEventListener('pagehide', cancel);
        window.removeEventListener('app-page-leaving', cancel);
        if (alternateDurationRequest === controller) alternateDurationRequest = null;
      }
    },

    // The source picker edits the saved occurrence. A source ID used by an
    // earlier Play request is not an exact pin unless the listener chose it.
    sourceOpen: false, sourceLoading: false, sourceBusy: false, sourceMissing: false,
    sourceHadChoice: false,
    sourceTitle: '', sourceOccurrence: null, sourceRevision: '', sourceSelected: '',
    sourceChoices: [], sourceStatus: '',
    get sourceHasAvailable() { return this.sourceChoices.some(copy => copy.available); },
    get sourceHasLocal() { return this.sourceChoices.some(copy => copy.available && copy.source === 'local'); },
    get sourceHasYouTube() { return this.sourceChoices.some(copy => copy.available && copy.source === 'youtube'); },
    get sourceCanSave() {
      if (this.sourceLoading || !this.sourceSelected || this.sourceSelected === 'missing') return false;
      if (this.sourceSelected === 'automatic') return this.sourceHasAvailable || this.sourceHadChoice;
      if (this.sourceSelected === 'local') return this.sourceHasLocal;
      if (this.sourceSelected === 'youtube') return this.sourceHasYouTube;
      if (this.sourceSelected.startsWith('pin:')) {
        const id = Number(this.sourceSelected.slice(4));
        return this.sourceChoices.some(copy => copy.source_id === id && copy.available);
      }
      return false;
    },
    async chooseSource(_vid, title, occurrence) {
      if (!occurrence || this.sourceBusy) return;
      sourceRequest?.abort();
      const controller = new AbortController();
      sourceRequest = controller;
      this.sourceOpen = true; this.sourceLoading = true;
      this.sourceTitle = title; this.sourceOccurrence = occurrence;
      this.sourceStatus = ''; this.sourceChoices = []; this.sourceSelected = '';
      this.sourceMissing = false; this.sourceHadChoice = false;
      try {
        const response = await fetch(`/playlist/${this.pid}/source/${occurrence}`,
          {signal: AbortSignal.any([controller.signal, AbortSignal.timeout(5000)])});
        if (!response.ok) throw new Error('Source choices unavailable');
        const data = await response.json();
        if (controller !== sourceRequest || !this.sourceOpen) return;
        this.sourceRevision = data.revision;
        this.sourceChoices = data.sources;
        this.sourceHadChoice = !!(data.pin || data.policy);
        const pinned = data.sources.find(copy => copy.source_id === data.pin);
        this.sourceMissing = !!(data.pin && !pinned?.available) ||
          !!(data.policy && !data.sources.some(copy => copy.source === data.policy && copy.available));
        this.sourceSelected = data.pin ? (pinned?.available ? `pin:${data.pin}` : 'missing') :
          data.policy || 'automatic';
      } catch (error) {
        if (controller === sourceRequest && this.sourceOpen) {
          console.debug('[Playlist source] choices unavailable', error);
          this.sourceStatus = 'Could not check copies. Close and try again.';
        }
      } finally {
        if (controller === sourceRequest) this.sourceLoading = false;
      }
    },
    closeSource() {
      if (this.sourceBusy) return;
      this.sourceOpen = false;
      sourceRequest?.abort(); sourceRequest = null;
    },
    async saveSource() {
      if (this.sourceBusy || !this.sourceCanSave) return;
      const occurrence = this.sourceOccurrence;
      const choice = this.sourceSelected;
      const body = new URLSearchParams({revision: this.sourceRevision,
        policy: choice.startsWith('pin:') ? 'pin' : choice});
      if (choice.startsWith('pin:')) body.set('pin', choice.slice(4));
      this.sourceBusy = true; this.sourceStatus = '';
      try {
        const response = await fetch(`/playlist/${this.pid}/source/${occurrence}`, {
          method: 'POST', body, signal: AbortSignal.timeout(5000),
        });
        if (!response.ok) throw new Error('Source choice not confirmed');
        window.location.reload();
      } catch (error) {
        console.debug('[Playlist source] save not confirmed', error);
        // An uncertain write must be read back before another attempt. Reopen
        // the picker to fetch the current saved choice and revision.
        this.sourceSelected = 'missing';
        this.sourceStatus = 'Choice not confirmed. Close and reopen to check it before trying again.';
      } finally {
        this.sourceBusy = false;
      }
    },
    alternateAdded(event) {
      this.altAdding = false;
      if (event.detail.xhr.getResponseHeader('X-Playlist-Version-Conflict')) return;
      if (event.detail.xhr.status >= 200 && event.detail.xhr.status < 300) {
        this.altStatus = '';
        this.closeAlternates();
      } else this.altStatus = 'Addition was not confirmed. Review the playlist before adding again.';
    },

    // remove-track confirmation modal
    rmOpen: false, rmBusy: false, rmErr: '', rmVid: '', rmTitle: '', rmOccurrence: null,
    removeTrack(vid, title, occurrence = null) {
      this.rmVid = vid || ''; this.rmOccurrence = occurrence; this.rmTitle = title; this.rmErr = ''; this.rmOpen = true;
    },
    async confirmRemove() {
      if (this.rmBusy) return;
      this.rmBusy = true;
      this.rmErr = '';
      const selector = this.rmOccurrence ? `[data-occurrence="${this.rmOccurrence}"]` : `[data-vid="${CSS.escape(this.rmVid)}"]`;
      const tr = this.$refs.body.querySelector('tr.srow' + selector);
      // Only a confirmed success removes the row and closes this action. A
      // failed receipt leaves it open for the GET reconciliation owner.
      try {
        await htmx.ajax('POST', `/playlist/${this.pid}/remove-track`,
          { source: this.$refs.removeSubmit, values: { video_id: this.rmVid, occurrence_id: this.rmOccurrence || '' }, target: tr, swap: 'outerHTML' });
      } catch (e) { /* The request event retains the action's unresolved status. */ }
      finally { this.rmBusy = false; }
    },
    removeFinished(event) {
      this.rmBusy = false;
      if (event.detail.xhr.status >= 200 && event.detail.xhr.status < 300) this.rmOpen = false;
      else this.rmErr = 'Removal was not confirmed. Review the playlist before removing again.';
    },

    // --- drag-and-drop reorder via SortableJS (floating drag clone + ghost placeholder) ---
    initSortable() {
      const tb = this.$refs.body;
      if (!tb || typeof Sortable === 'undefined') return;
      this._sortable?.destroy();
      this._sortable = Sortable.create(tb, {
        handle: '.drag-handle',
        disabled: this.selecting || this.key !== '', // only draggable in the true order outside selection
        draggable: 'tr.srow',
        animation: 160,
        // Native drag image (a faithful, full-width snapshot of the row) floats under the cursor.
        // A fallback clone would detach the <tr> from the table and collapse its columns.
        ghostClass: 'srow-ghost',            // the placeholder shown at the insert point
        chosenClass: 'srow-chosen',
        onEnd: (e) => {
          this.renumber();
          if (e.oldIndex === e.newIndex) return;
          const moved = e.item.dataset.vid;
          const next = e.item.nextElementSibling;
          const beforeVid = next && next.classList.contains('srow') ? next.dataset.vid : '';
          // htmx persists the new order (no swap: the DOM is already reordered); on failure the
          // server replies HX-Refresh to reload and resync the true order.
          htmx.ajax('POST', `/playlist/${this.pid}/reorder`,
            { values: { video_id: moved, before_video_id: beforeVid,
                occurrence_id: e.item.dataset.occurrence || '', before_occurrence_id: next?.dataset.occurrence || '' }, swap: 'none' });
        },
      });
    },
    renumber() {
      this.$refs.body.querySelectorAll('tr.srow .rownum').forEach((el, i) => { el.textContent = i + 1; });
    },

  };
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
