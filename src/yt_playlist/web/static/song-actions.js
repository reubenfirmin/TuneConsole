// Launchers carry song data only. Every view uses the same menu, dialog, and operations.
document.addEventListener('click', event => {
  const trigger = event.target.closest('[data-song]');
  if (!trigger) return;
  event.preventDefault();
  event.stopPropagation();
  window.dispatchEvent(new CustomEvent('song-menu-open', { detail: {
    trigger, song: JSON.parse(trigger.dataset.song), context: JSON.parse(trigger.dataset.songContext || '{}'),
    action: trigger.dataset.songAction
  }}));
});

// Refresh every visible copy without replacing rows, player state, or the page.
function applySongMetadata(id, metadata, field = 'video_id') {
  const { title, artist = '', genre = '', year = '' } = metadata;
  for (const button of document.querySelectorAll('[data-song]')) {
    const song = JSON.parse(button.dataset.song);
    if (song[field] !== id) continue;
    button.dataset.song = JSON.stringify({ ...song, title, artist });
    button.setAttribute('aria-label', 'More actions for ' + title);
    const row = button.closest('tr, .gen-row, .rt-row, .tile');
    if (!row) continue;
    const setText = (selector, value) => {
      for (const node of row.querySelectorAll(selector)) {
        // Chart titles also contain an external-link icon.
        node.replaceChildren(document.createTextNode(value), ...node.children);
        if (node.hasAttribute('title')) node.title = value;
        if (node.closest('td[title]')) node.closest('td').title = value;
      }
    };
    setText('.ptitle, .gen-title, .rt-c-title, .tile-cap-title', title);
    setText('.gen-artist, .rt-c-artist', artist);
    setText('.rt-c-genre', genre);
    setText('.rt-c-year', year || '');
    for (const credit of row.querySelectorAll('[data-artist-credit]')) {
      const links = metadata.artist_links || [];
      const nodes = [];
      for (const [index, value] of links.entries()) {
        if (index) nodes.push(document.createTextNode(', '));
        const node = document.createElement(value.href ? 'a' : 'span');
        node.className = 'alink';
        if (value.href) node.href = value.href;
        node.textContent = value.name;
        nodes.push(node);
      }
      credit.replaceChildren(...(nodes.length ? nodes : [document.createTextNode(artist)]));
    }
    for (const node of row.querySelectorAll('.ydisplay')) node.textContent = year || '—';
    for (const node of row.querySelectorAll('.genre-display-wrap')) {
      const label = document.createElement('span');
      label.className = genre ? 'gtag' : 'muted ghint';
      if (genre) {
        const text = document.createElement('span');
        text.className = 'gtag-label';
        text.textContent = genre;
        label.title = genre;
        label.append(text);
      } else label.textContent = '—';
      node.replaceChildren(label);
      if (node.closest('td[title]')) node.closest('td').title = genre;
    }
    const caption = row.querySelector('.tile-cap-sub');
    if (caption) caption.textContent = [artist, song.album].filter(Boolean).join(' · ');
    const input = row.querySelector('input[name="track"]');
    if (input) input.value = JSON.stringify({ ...JSON.parse(input.value), title, artist });
    row.dataset.title = row.matches('tr') ? title.toLowerCase() : title;
    row.dataset.artist = row.matches('tr') ? artist.toLowerCase() : artist;
    row.dataset.genre = genre.toLowerCase();
    row.dataset.year = String(year || 0);
  }
  window.dispatchEvent(new CustomEvent('song-metadata-updated', { detail: {
    ...(field === 'recording_id' ? {recordingId: id} : {videoId: id}), title, artist
  } }));
}

function genreLookupStatus(event) {
  // Provider diagnostics stay in logs, including warnings in successful streams.
  if (event.type === 'err' || (event.type === 'end' && event.error))
    return 'Genre lookup did not finish. Your changes are kept.';
  if (event.warning || event.deferred)
    return 'Some suggestions are not available yet. Checking the rest…';
  if (event.type === 'done') return 'Genre lookup finished.';
  return 'Looking up genres…';
}

function metadataTarget(song) {
  const field = song.local_metadata && song.local_id ? 'local_id' :
    song.recording_id ? 'recording_id' : song.local_id ? 'local_id' : 'video_id';
  const id = song[field];
  return { field, id, key: `${field}:${id}` };
}

function metadataValues(track, local = false) {
  return { title: track.title, artist: track.artist ?? '', genre: track.genre ?? '', year: String(track.year ?? ''),
    ...(local ? { album: track.album ?? '' } : {}) };
}

function songActions() {
  // Keep DOM nodes and the originating Alpine scope outside reactive data.
  let trigger = null, owner = null, request = 0, lookupStream = null, maintenanceObserver = null;
  let lookupTimer, lookupController;
  const stopStream = () => { clearTimeout(lookupTimer); lookupStream?.close(); lookupStream = null; };
  const stopLookup = () => { stopStream(); lookupController?.abort(); lookupController = null; };
  const metadataSaves = new Map();
  const metadataEdits = new Map();
  function markMetadataEdit({field, id}, pending) {
    for (const button of document.querySelectorAll('[data-song]')) {
      if (JSON.parse(button.dataset.song)[field] !== id) continue;
      let notice = button.querySelector('.song-edit-status');
      if (!pending) { notice?.remove(); button.removeAttribute('aria-description'); continue; }
      if (notice) continue;
      notice = document.createElement('span');
      notice.className = 'song-edit-status';
      notice.setAttribute('role', 'status');
      notice.textContent = 'Edit not confirmed';
      button.setAttribute('aria-description', 'Metadata edit not confirmed. Open Edit Metadata to review.');
      button.append(notice);
    }
  }
  return {
    song: {}, context: {}, mode: 'create', name: '', query: '', selected: '', conflictPlaylist: '',
    playlists: [], multipleIdentities: false, loading: false, busy: false, error: '', result: null,
    readOnly: document.documentElement.dataset.libraryWritesPaused === 'true',
    metadata: { title: '', artist: '', genre: '', year: '' }, initialMetadata: {}, originals: {},
    metadataLoaded: false, metadataPending: false, metadataNeedsCheck: false,
    trackId: null, genreOptions: [], genres: [],
    lookupRunning: false, lookupStatus: '',
    reasons: [['vibe', 'Wrong vibe'], ['era', 'Wrong era'], ['mainstream', 'Too mainstream'],
              ['own_it', 'Already know it'], ['artist', 'Not this artist']],
    init() {
      maintenanceObserver = new MutationObserver(() => {
        this.readOnly = document.documentElement.dataset.libraryWritesPaused === 'true';
      });
      maintenanceObserver.observe(document.documentElement, { attributes: true, attributeFilter: ['data-library-writes-paused'] });
    },
    show(detail) {
      if (this.$refs.dialog.open) return;
      const wasOpen = this.$refs.menu.matches(':popover-open');
      const same = trigger === detail.trigger;
      if (wasOpen) this.$refs.menu.hidePopover();
      if (trigger) trigger.setAttribute('aria-expanded', 'false');
      if (wasOpen && same) return;
      request++;
      trigger = detail.trigger;
      owner = Alpine.$data(trigger);
      this.song = detail.song;
      this.metadataPending = metadataEdits.has(metadataTarget(this.song).key);
      this.context = detail.context;
      if (['create', 'add', 'metadata'].includes(detail.action)) {
        this.openDialog(detail.action);
        return;
      }
      this.$nextTick(() => {
        const menu = this.$refs.menu, rect = trigger.getBoundingClientRect();
        menu.showPopover({ source: trigger });
        menu.style.left = Math.max(8, Math.min(rect.right - menu.offsetWidth, innerWidth - menu.offsetWidth - 8)) + 'px';
        const top = rect.bottom + menu.offsetHeight + 12 <= innerHeight
          ? rect.bottom + 4 : rect.top - menu.offsetHeight - 4;
        menu.style.top = Math.max(8, top) + 'px';
        trigger.setAttribute('aria-expanded', 'true');
        menu.querySelector('[role="menuitem"]').focus();
      });
    },
    menuToggled(event) {
      if (event.newState === 'closed' && trigger) trigger.setAttribute('aria-expanded', 'false');
    },
    closeMenu() {
      this.$refs.menu.hidePopover();
    },
    menuKey(event) {
      const items = [...this.$refs.menu.querySelectorAll('[role="menuitem"]')].filter(el => !el.matches(':disabled') && el.getClientRects().length);
      const index = items.indexOf(document.activeElement);
      let next;
      if (event.key === 'ArrowDown') next = (index + 1) % items.length;
      if (event.key === 'ArrowUp') next = (index - 1 + items.length) % items.length;
      if (event.key === 'Home') next = 0;
      if (event.key === 'End') next = items.length - 1;
      if (next !== undefined) { event.preventDefault(); items[next].focus(); }
      if (event.key === 'Escape' || event.key === 'Tab') {
        if (event.key === 'Escape') event.preventDefault();
        this.closeMenu();
        trigger?.focus();
      }
    },
    async play() {
      this.closeMenu();
      try {
        if (this.context.playlist && this.context.pid)
          await tcPlayPlaylist(this.context.pid, this.context.play_index);
        else if (this.context.play_url) await tcPlay(this.context.play_url);
        else await tcPlaySong(this.song);
      } catch (error) { console.debug('[Song playback] request not confirmed', error); }
    },
    similar() {
      this.closeMenu();
      const pid = this.context.playlist ? owner.pid : this.context.pid;
      const query = pid ? '?pid=' + encodeURIComponent(pid) : '';
      htmx.ajax('GET', trackUrl(this.song).split('?')[0] + '/similar' + query,
        { target: '#similar-modal', swap: 'innerHTML' });
    },
    reviewLocal() {
      this.closeMenu();
      htmx.ajax('GET', `/library/local/${encodeURIComponent(this.context.local_id)}/review`, {
        target: '#local-recording-review', swap: 'innerHTML',
      });
    },
    localAction(action) {
      this.closeMenu();
      owner[action](this.song.video_id, this.song.title, this.context.occurrence_id);
    },
    async mood(direction) {
      this.closeMenu();
      const target = owner;
      await htmx.ajax('POST', '/recs/mood', { values: {
        keys: JSON.stringify([this.context.mood_key]), dir: direction
      }, swap: 'none' });
      target.mood = direction;
    },
    dismiss(reason) {
      this.closeMenu();
      const values = { item: this.context.key, surface: 'suggest', scope: this.context.pid,
        kind: 'dismiss', reason };
      if (reason === 'artist') values.axis = 'artist:' + this.song.artist;
      htmx.ajax('POST', '/recs/feedback', { values, target: trigger.closest('.tile'), swap: 'outerHTML' });
    },
    destroy() { request++; stopLookup(); maintenanceObserver?.disconnect(); },
    leavePage() {
      request++;
      stopLookup();
      this.closeMenu();
      this.$refs.dialog.close();
      this.busy = false;
    },
    async openDialog(mode) {
      if (document.documentElement.dataset.libraryWritesPaused === 'true') return;
      stopLookup();
      this.closeMenu();
      this.mode = mode;
      this.name = this.song.title;
      this.query = ''; this.selected = ''; this.playlists = []; this.conflictPlaylist = '';
      this.error = ''; this.result = null; this.busy = false;
      this.metadata = metadataValues(this.song, !!(this.song.recording_id || this.song.local_id));
      this.originals = {}; this.metadataLoaded = false; this.trackId = null;
      this.metadataNeedsCheck = false;
      this.genreOptions = []; this.genres = []; this.lookupStatus = ''; this.lookupRunning = false;
      this.loading = mode !== 'create';
      const current = ++request;
      this.$refs.dialog.showModal();
      const focus = mode === 'metadata' ? 'metadataTitle' : mode === 'create' ? 'name' : 'search';
      this.focusDialog(focus);
      if (mode === 'create') return;
      try {
        // Reopening the same song waits for its pending write before reading defaults.
        if (mode === 'metadata') {
          const target = metadataTarget(this.song);
          await metadataSaves.get(target.key);
          if (current === request) await this.readMetadata(target, current, metadataEdits.get(target.key));
        } else {
          const target = metadataTarget(this.song);
          const data = await this.json('/songs/playlists?' + new URLSearchParams({[target.field]: target.id}));
          if (current !== request) return;
          this.playlists = data.playlists;
          this.multipleIdentities = data.multiple_identities;
        }
      } catch (error) {
        if (current === request) this.error = error.message;
      } finally {
        if (current === request) {
          this.loading = false;
          this.focusDialog(focus);
        }
      }
    },
    async readMetadata(target, current, edit, { acknowledged = false, closeOnMatch = false } = {}) {
      const {field, id, key} = target;
      const local = field !== 'video_id';
      const query = new URLSearchParams({[field]: id});
      if (!acknowledged && edit?.changes.genre !== undefined) query.set('proposed_genre', edit.changes.genre);
      let data;
      try {
        data = await this.json('/songs/metadata?' + query);
      } catch (error) {
        if (!edit) throw error;
      }
      if (!closeOnMatch && current !== request) return;
      const track = data?.metadata;
      const values = metadataValues(track ?? (edit?.song ?? this.song), local);
      const pending = Object.fromEntries(Object.entries(edit?.changes ?? {}).filter(([field, value]) =>
        !track || (field === 'genre' ? !data.genre_matches : values[field] !== value)));
      const confirmed = edit && track && (acknowledged || !Object.keys(pending).length);
      if (edit) {
        if (confirmed) metadataEdits.delete(key);
        else metadataEdits.set(key, edit);
        if (this.song[field] === id) this.metadataPending = !confirmed;
        markMetadataEdit(target, !confirmed);
        if (track && field === 'local_id') {
          window.dispatchEvent(new CustomEvent('local-song-metadata-updated', {detail: {localId: id, ...values}}));
          htmx.trigger(document.body, 'local-tracks-changed');
        } else if (track) applySongMetadata(id, { ...track, ...values }, field);
      }
      if (current !== request) return;
      if (confirmed && closeOnMatch) {
        this.closeDialog();
        return;
      }
      this.metadataLoaded = true;
      this.metadataNeedsCheck = !data;
      if (data) {
        this.initialMetadata = values;
        this.metadata = { ...values, ...(confirmed ? {} : pending) };
        this.originals = { title: track?.orig_title, artist: track?.orig_artist, album: track?.orig_album };
        this.trackId = track?.track_id;
        this.genreOptions = data.genre_options; this.genres = data.genres;
        this.error = edit && !confirmed ? 'This edit was not confirmed. Review your changes before saving again.' : '';
      } else {
        this.metadata = { ...edit.draft };
        this.error = 'Check the saved values before saving again. Your changes are kept.';
      }
    },
    get metadataSavedValues() {
      if (!this.metadataPending || this.metadataNeedsCheck || this.mode !== 'metadata' || this.loading || this.busy) return '';
      const differing = Object.entries(this.initialMetadata)
        .filter(([field, value]) => this.metadata[field] !== value)
        .map(([field, value]) => `${field} ${value ? `“${value}”` : '(blank)'}`);
      return differing.length ? 'Currently saved ' + differing.join(', ') + '.' : '';
    },
    async lookupGenres() {
      if (this.lookupRunning || !this.trackId) return;
      const current = request;
      const controller = lookupController = new AbortController();
      const active = () => current === request && lookupController === controller;
      this.lookupRunning = true; this.lookupStatus = 'Looking up genres…';
      const unavailable = () => {
        if (!active()) return;
        stopLookup();
        this.lookupRunning = false;
        this.lookupStatus = 'Genre lookup did not finish. Your changes are kept.';
      };
      const watch = () => { clearTimeout(lookupTimer); lookupTimer = setTimeout(unavailable, 20000); };
      try {
        const job = await this.json(`/track/${this.trackId}/genre-lookup`, {}, controller.signal);
        if (!active()) return;
        if (!Number.isSafeInteger(job.job_id)) throw new Error('Invalid genre lookup job');
        const stream = lookupStream = new EventSource(`/track/genre-lookup/events/${job.job_id}`);
        watch();
        stream.onmessage = async message => {
          if (!active()) { stream.close(); return; }
          let event;
          try {
            event = JSON.parse(message.data);
            if (!event || typeof event !== 'object') throw new Error('Invalid genre lookup progress');
          }
          catch (error) { console.warn('Genre lookup progress could not be read', error); unavailable(); return; }
          watch();
          this.lookupStatus = genreLookupStatus(event);
          if (event.type !== 'end') return;
          stopStream();
          if (event.error) { stopLookup(); this.lookupRunning = false; return; }
          try {
            const target = metadataTarget(this.song);
            const data = await this.json('/songs/metadata?' + new URLSearchParams({[target.field]: target.id}),
              undefined, controller.signal);
            if (active()) {
              this.genreOptions = data.genre_options;
              this.lookupStatus = data.genre_options.length ? 'Choose a suggestion or enter your own genre.' : 'No genre suggestions found.';
            }
          } catch (error) {
            console.warn('Genre suggestions could not be refreshed', error);
            if (active()) this.lookupStatus = 'Suggestions are not available yet. Your changes are kept.';
          } finally { if (active()) { stopLookup(); this.lookupRunning = false; } }
        };
        stream.onerror = unavailable;
      } catch (error) {
        console.warn('Genre lookup start was not confirmed', error);
        if (active()) {
          stopLookup();
          this.lookupRunning = false;
          this.lookupStatus = 'Genre lookup was not confirmed. Your changes are kept.';
        }
      }
    },
    focusDialog(ref) {
      // Alpine reveals x-show elements on the next frame, after its reactive tick.
      const current = request;
      this.$nextTick(() => requestAnimationFrame(() => {
        if (request !== current || !this.$refs.dialog.open) return;
        const active = document.activeElement;
        // A delayed load must not move focus after the user starts editing a field.
        if (active?.matches('input') && active !== this.$refs[ref] &&
            this.$refs.dialog.contains(active) && active.getClientRects().length) return;
        this.$refs[ref].focus();
        if (ref === 'name') {
          this.$refs.name.select();
          this.$refs.name.scrollLeft = 0;
        }
      }));
    },
    closeDialog() {
      if (this.busy && this.mode !== 'metadata') return;
      request++;
      stopLookup();
      this.$refs.dialog.close();
      this.busy = false;
      trigger?.focus();
      if (this.result && (this.context.refresh_on_save || this.result.url === location.pathname)) location.replace(location.href);
    },
    backdropClick(event) {
      if (event.target !== this.$refs.dialog) return;
      const rect = this.$refs.dialog.getBoundingClientRect();
      if (event.clientX < rect.left || event.clientX > rect.right ||
          event.clientY < rect.top || event.clientY > rect.bottom) this.closeDialog();
    },
    trapFocus(event) {
      const items = [...this.$refs.dialog.querySelectorAll('button, input, a[href]')]
        .filter(el => !el.disabled && el.getClientRects().length);
      const first = items[0], last = items.at(-1);
      if (!first) { event.preventDefault(); return; }
      if (event.shiftKey && document.activeElement === first) {
        event.preventDefault(); last.focus();
      } else if (!event.shiftKey && document.activeElement === last) {
        event.preventDefault(); first.focus();
      }
    },
    matches() {
      const query = this.query.trim().toLocaleLowerCase();
      return this.playlists.filter(p => (p.title + ' ' + p.identity).toLocaleLowerCase().includes(query));
    },
    async json(url, body, cancellation) {
      let validation;
      const messages = {
        playlist_missing: 'Playlist no longer exists',
        main_account_required: 'Choose a main account in Setup before continuing.',
        account_disconnected: 'The required account is not connected',
        song_playlist_name_required: 'Choose a song and give the playlist a name.',
        playlist_regular_required: 'Choose a regular playlist.',
        playlist_account_disconnected: "That playlist's account isn't connected.",
        song_add_rejected: "YouTube couldn't add this song. Please try another song or playlist."
      };
      try {
        const timeout = AbortSignal.timeout(20000);
        const signal = cancellation ? AbortSignal.any([cancellation, timeout]) : timeout;
        const response = await fetch(url, body === undefined ? { signal } : {
          method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body),
          signal
        });
        const data = await response.json();
        if (response.ok || (response.status === 409 && data?.code === 'version_conflict')) return data;
        if ([400, 422].includes(response.status) && Object.hasOwn(messages, data?.code)) validation = messages[data.code];
        throw new Error('Song request returned ' + response.status);
      } catch (error) {
        console.debug('[Song actions] Request unavailable', url, error);
        throw new Error(validation || (body === undefined
          ? 'Song details are unavailable. Try opening this control again.'
          : 'This change was not confirmed. Review it before trying again.'));
      }
    },
    saveMetadata() {
      const target = metadataTarget(this.song);
      const {key} = target;
      if (!this.metadataLoaded || this.busy || metadataSaves.has(key)) return;
      const checkOnly = this.metadataNeedsCheck;
      const draft = { ...this.metadata };
      const changes = Object.fromEntries(Object.entries(draft)
        .filter(([field, value]) => value !== this.initialMetadata[field])
        .map(([field, value]) => [field, value.trim()])
        .filter(([field, value]) => value !== this.initialMetadata[field]));
      const edit = checkOnly ? metadataEdits.get(key) : { song: { ...this.song }, draft, changes };
      if (!checkOnly && !Object.keys(changes).length) {
        metadataEdits.delete(key);
        this.metadataPending = false;
        markMetadataEdit(target, false);
        this.closeDialog();
        return;
      }
      const current = ++request;
      stopLookup();
      this.lookupRunning = false;
      this.busy = true; this.error = '';
      const save = async () => {
        try {
          const song = target.field === 'local_id' ? {local_id: target.id} : edit.song;
          const acknowledged = !checkOnly && await this.json('/songs/metadata', { song, ...edit.changes })
            .then(() => true, () => false);
          await this.readMetadata(target, current, edit, { acknowledged, closeOnMatch: true });
        } finally {
          metadataSaves.delete(key);
          if (current === request) this.busy = false;
        }
      };
      metadataSaves.set(key, save());
    },
    async submit(override = false) {
      if (this.busy || this.loading || this.result) return;
      if (this.mode === 'metadata') { this.saveMetadata(); return; }
      const current = request;
      const song = { ...this.song };
      const creating = this.mode === 'create';
      const body = creating ? { song, name: this.name.trim() } : { song, playlist_id: Number(this.selected) };
      if (!creating && override === true && this.conflictPlaylist === this.selected) body.allow_version_conflict = true;
      this.busy = true; this.error = '';
      try {
        const result = await this.json(creating ? '/songs/create-playlist' : '/songs/add-to-playlist', body);
        if (result.code === 'version_conflict') {
          if (current === request && Number(this.selected) === body.playlist_id) {
            this.conflictPlaylist = this.selected;
            this.error = result.detail;
          }
          return;
        }
        if (current === request) {
          this.result = result;
          this.focusDialog('resultLink');
        }
        // Search still needs the confirmed membership if the original dialog has closed.
        if (result.added !== false && result.status !== 'partial') {
          window.dispatchEvent(new CustomEvent('song-playlist-updated', {detail: song}));
        }
      } catch (error) {
        if (current === request) this.error = error.message || 'Couldn’t save this song. Please try again.';
      } finally {
        if (current === request) this.busy = false;
      }
    }
  };
}
let catalogReviewWasOpen = false;
document.addEventListener('htmx:beforeSwap', (event) => {
  if (event.detail.target?.id === 'local-recording-association') {
    catalogReviewWasOpen = !!event.detail.target.querySelector('.catalog-review-versions[open]');
  }
});
document.addEventListener('htmx:afterSwap', () => {
  if (!catalogReviewWasOpen) return;
  document.querySelector('#local-recording-association .catalog-review-versions')?.setAttribute('open', '');
  catalogReviewWasOpen = false;
});

document.addEventListener('htmx:afterSwap', (event) => {
  if (event.detail.target?.id !== 'local-recording-association') return;
  const association = document.getElementById('local-recording-association');
  const dialog = association?.closest('dialog.local-recording-review');
  if (!dialog) return;
  const selected = event.detail.xhr?.getResponseHeader('X-Local-Recording-Selected');
  if (selected) dialog.dataset.selectedRecording = selected;
  // Confirmation schedules verification. Close only after the saved choice
  // becomes an identified recording, including a later polling response.
  if (dialog.dataset.selectedRecording
      && association.dataset.identifiedRecording === dialog.dataset.selectedRecording) {
    dialog.close();
    dialog.remove();
    htmx.trigger(document.body, 'local-tracks-changed');
  }
});
