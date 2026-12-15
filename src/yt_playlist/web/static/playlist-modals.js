/* Playlist-only CRUD modals (alternates, remove-track) and SortableJS reorder. */
window.tcPlaylistRowControls = function tcPlaylistRowControls(pid, editRevision = '') {
  let alternateRequest = null;
  let alternateDurationRequest = null;
  function applyLikeButton(btn, likeStatus) {
    const liked = likeStatus === 'LIKE';
    btn.dataset.ratingStatus = likeStatus;
    btn.classList.toggle('on', liked);
    btn.setAttribute('aria-pressed', liked ? 'true' : 'false');
    btn.title = liked ? 'Remove from your Liked Music' : 'Add to your Liked Music';
    btn.querySelector('svg')?.setAttribute('fill', liked ? 'currentColor' : 'none');
  }
  function buttonSubject(btn) {
    return {
      recordingId: Number(btn.dataset.recordingId) || null,
      videoId: btn.dataset.videoId || null,
    };
  }
  function setSelectionHandles(body, selecting) {
    if (!body) return;
    const title = selecting ? 'Select track' : 'Drag to reorder';
    for (const cell of body.querySelectorAll('.drag-handle')) cell.title = title;
    for (const cb of body.querySelectorAll('.playlist-row-select')) cb.checked = false;
  }
  return {
    pid, editRevision,
    selecting: false, selectedRows: {},
    _sortable: null,
    _onBodyClick: null, _onBodyChange: null, _onTrackLikeChanged: null, _onTrackAdded: null,
    trackBody() {
      return this.$refs.body || this.$root?.querySelector('#playlist-track-body') || document.getElementById('playlist-track-body');
    },
    init() {
      const tb = this.trackBody();
      if (!tb) return;
      const syncRatings = scope => {
        if (!window.tcRatings) return;
        for (const btn of (scope || tb).querySelectorAll('.like-btn[data-like-btn]')) {
          const current = window.tcRatings.current(buttonSubject(btn));
          if (current) applyLikeButton(btn, current);
        }
      };
      syncRatings(tb);
      this._onBodyClick = event => {
        const playBtn = event.target.closest('.pl-play[data-play-playlist]');
        if (playBtn && tb.contains(playBtn)) {
          const playlistId = playBtn.dataset.playPlaylist;
          if (playlistId !== '') tcPlayPlaylist(Number(playlistId), Number(playBtn.dataset.playIndex)).catch(tcPlaybackError);
          return;
        }
        const likeBtn = event.target.closest('.like-btn[data-like-btn]');
        if (likeBtn && tb.contains(likeBtn)) {
          const current = likeBtn.dataset.ratingStatus || 'INDIFFERENT';
          const desired = current === 'LIKE' ? 'INDIFFERENT' : 'LIKE';
          applyLikeButton(likeBtn, desired);
          if (event.detail > 0) likeBtn.blur();
          const entry = window.playbackController?.state?.()?.entry;
          window.tcRatings?.enqueue({
            ...buttonSubject(likeBtn),
            likeStatus: desired,
            listeningChoice: entry?.listeningChoice || '',
          });
        }
      };
      this._onBodyChange = event => {
        const checkbox = event.target.closest('.playlist-row-select[data-playlist-select]');
        if (checkbox && tb.contains(checkbox)) {
          this.selectTrack(Number(checkbox.dataset.playlistSelect), checkbox.checked);
        }
      };
      this._onTrackLikeChanged = event => {
        const detail = event.detail || {};
        const nextStatus = detail.likeStatus || (detail.liked ? 'LIKE' : 'INDIFFERENT');
        let targets = [];
        if (detail.recordingId) {
          targets = tb.querySelectorAll(`.like-btn[data-like-btn][data-recording-id="${CSS.escape(String(detail.recordingId))}"]`);
        } else if (detail.videoId) {
          targets = tb.querySelectorAll(`.like-btn[data-like-btn][data-video-id="${CSS.escape(String(detail.videoId))}"]`);
        }
        for (const btn of targets) applyLikeButton(btn, nextStatus);
      };
      this._onTrackAdded = () => {
        syncRatings(tb);
        if (this.selecting) {
          const last = tb.lastElementChild;
          const handle = last?.querySelector?.('.drag-handle');
          if (handle) handle.title = 'Select track';
        }
      };
      tb.addEventListener('click', this._onBodyClick);
      tb.addEventListener('change', this._onBodyChange);
      window.addEventListener('track-like-changed', this._onTrackLikeChanged);
      document.addEventListener('playlist-track-added', this._onTrackAdded);
    },
    destroy() {
      this.closeAlternates();
      this._sortable?.destroy();
      const tb = this.trackBody();
      if (tb && this._onBodyClick) tb.removeEventListener('click', this._onBodyClick);
      if (tb && this._onBodyChange) tb.removeEventListener('change', this._onBodyChange);
      if (this._onTrackLikeChanged) window.removeEventListener('track-like-changed', this._onTrackLikeChanged);
      if (this._onTrackAdded) document.removeEventListener('playlist-track-added', this._onTrackAdded);
    },
    beginSelection() {
      this.selectedRows = {};
      this.selecting = true;
      setSelectionHandles(this.trackBody(), true);
      this._sortable?.option('disabled', true);
    },
    cancelSelection() {
      this.selecting = false;
      this.selectedRows = {};
      setSelectionHandles(this.trackBody(), false);
      this._sortable?.option('disabled', this.key !== '');
    },
    selectTrack(index, checked) {
      this.selectedRows = {...this.selectedRows, [index]: checked};
    },
    get selectedCount() { return Object.values(this.selectedRows).filter(Boolean).length; },
    selectedTracks() {
      const tb = this.trackBody();
      if (!tb) return [];
      return Array.from(tb.querySelectorAll('tr.srow'))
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
      const tb = this.trackBody();
      if (!tb) return;
      const exists = (vid, occurrence) => !!tb.querySelector(occurrence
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
      const controller = new AbortController(), vid = this.altVid;
      alternateDurationRequest = controller;
      try {
        await window.tcFillAlternateDurations(
          results,
          videoId => `/playlist/${this.pid}/alternates/duration?video_id=${encodeURIComponent(videoId)}`,
          () => alternateDurationRequest === controller && this.altOpen && this.altVid === vid,
        );
      } finally {
        if (alternateDurationRequest === controller) alternateDurationRequest = null;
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
      const tb = this.trackBody();
      if (!tb) return;
      this.rmBusy = true;
      this.rmErr = '';
      const selector = this.rmOccurrence ? `[data-occurrence="${this.rmOccurrence}"]` : `[data-vid="${CSS.escape(this.rmVid)}"]`;
      const tr = tb.querySelector('tr.srow' + selector);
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
      const tb = this.trackBody();
      if (!tb || typeof Sortable === 'undefined') return;
      this._sortable?.destroy();
      this._sortable = Sortable.create(tb, {
        handle: '.drag-handle',
        disabled: this.selecting || this.key !== '', // only draggable in the true order outside selection
        draggable: 'tr.srow',
        animation: 160,
        ghostClass: 'srow-ghost',
        chosenClass: 'srow-chosen',
        onEnd: (e) => {
          this.renumber();
          if (e.oldIndex === e.newIndex) return;
          const moved = e.item.dataset.vid;
          const next = e.item.nextElementSibling;
          const beforeVid = next && next.classList.contains('srow') ? next.dataset.vid : '';
          htmx.ajax('POST', `/playlist/${this.pid}/reorder`,
            { values: { video_id: moved, before_video_id: beforeVid,
                occurrence_id: e.item.dataset.occurrence || '', before_occurrence_id: next?.dataset.occurrence || '' }, swap: 'none' });
        },
      });
    },
    renumber() {
      const tb = this.trackBody();
      if (!tb) return;
      tb.querySelectorAll('tr.srow .rownum').forEach((el, i) => { el.textContent = i + 1; });
    },
  };
};
