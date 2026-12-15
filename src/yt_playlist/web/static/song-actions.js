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
      node.replaceChildren(window.tcGenreBadge(genre));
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

function tcSongBookmark(initial) {
  let queue = Promise.resolve();
  let requestSeq = 0;
  return {
    video_id: initial.video_id || '',
    title: initial.title || '',
    artist: initial.artist || '',
    album: initial.album || '',
    album_browse_id: initial.album_browse_id || '',
    duration_s: initial.duration_s || null,
    thumbnail: initial.thumbnail || '',
    add_token: initial.add_token || '',
    remove_token: initial.remove_token || '',
    owned: !!initial.owned,
    retained: !!initial.retained,
    can_remove: !!initial.can_remove,
    status: '',
    get currentState() {
      return this.status || (this.owned ? 'saved' : 'new');
    },
    get label() {
      return {
        saved: !this.can_remove ? 'In library' : 'Remove from library',
        retry: 'Retry',
        new: 'Add to library',
      }[this.currentState];
    },
    toggle() {
      if (!this.video_id || (this.owned && !this.can_remove)) return;
      const nextSaved = !this.owned;
      const previous = {owned: this.owned, can_remove: this.can_remove};
      this.owned = nextSaved;
      this.can_remove = nextSaved && !this.retained;
      this.status = '';
      const seq = ++requestSeq;
      const payload = {
        video_id: this.video_id,
        saved: nextSaved,
        title: this.title,
        artist: this.artist,
        album: this.album || null,
        album_browse_id: this.album_browse_id || null,
        duration_s: this.duration_s,
        thumbnail: this.thumbnail || null,
        add_token: this.add_token || '',
        remove_token: this.remove_token || '',
      };
      queue = queue.then(async () => {
        try {
          const response = await fetch('/track/collection', {
            method: 'POST',
            headers: {'Content-Type': 'application/json'},
            body: JSON.stringify(payload),
            signal: AbortSignal.timeout(15000),
          });
          if (!response.ok) throw new Error('Save failed: ' + response.status);
          const result = await response.json();
          if (seq !== requestSeq) return;
          this.owned = !!result.owned;
          this.can_remove = !!result.can_remove;
          this.status = '';
          window.dispatchEvent(new CustomEvent('music-song-saved', {
            detail: {video_id: this.video_id, owned: this.owned, can_remove: this.can_remove, state: result.state},
          }));
        } catch (error) {
          console.debug('[Song bookmark] collection save failed', error);
          if (seq !== requestSeq) return;
          this.owned = previous.owned;
          this.can_remove = previous.can_remove;
          this.status = 'retry';
        }
      });
    },
  };
}

let activeAlternateDurationRequest = null;
function tcFillAlternateDurations(results, durationUrlFor, isActive = () => true) {
  activeAlternateDurationRequest?.abort();
  const checkboxRows = Array.from(results.querySelectorAll('input[name="track"]'))
    .filter(input => !JSON.parse(input.value).duration)
    .map(input => {
      const track = JSON.parse(input.value);
      return {node: input, row: input.closest('.alt-row'), videoId: track.videoId, track, input};
    });
  const missingRows = checkboxRows.length ? checkboxRows
    : Array.from(results.querySelectorAll('.alt-row[data-missing-duration="true"][data-video-id]'))
      .map(row => ({node: row, row, videoId: row.dataset.videoId, track: null, input: null}));
  if (!missingRows.length) return Promise.resolve();
  const controller = new AbortController();
  activeAlternateDurationRequest = controller;
  const current = () => activeAlternateDurationRequest === controller &&
    results.isConnected && !controller.signal.aborted && isActive();
  const cancel = () => controller.abort();
  const timer = setTimeout(cancel, 20000);
  window.addEventListener('pagehide', cancel, {once: true});
  window.addEventListener('app-page-leaving', cancel, {once: true});
  const fill = async () => {
    while (missingRows.length && current()) {
      const entry = missingRows.shift();
      try {
        const response = await fetch(durationUrlFor(entry.videoId), {signal: controller.signal});
        if (!response.ok) continue;
        const data = await response.json();
        if (!current() || !entry.node.isConnected) return;
        if (data.video_id !== entry.videoId || !Number.isInteger(data.duration) || data.duration <= 0) continue;
        if (entry.input && entry.track) {
          const value = JSON.stringify({...entry.track, duration: data.duration});
          entry.input.value = value;
          entry.input.setAttribute('value', value);
        } else if (entry.row) {
          delete entry.row.dataset.missingDuration;
        }
        const durEl = entry.row?.querySelector('.alt-dur');
        if (durEl) durEl.textContent = `${Math.floor(data.duration / 60)}:${String(data.duration % 60).padStart(2, '0')}`;
      } catch (error) {
        if (current()) console.debug('[Alternate versions] duration unavailable', error);
      }
    }
  };
  return Promise.all(Array.from({length: Math.min(3, missingRows.length)}, fill)).finally(() => {
    clearTimeout(timer);
    window.removeEventListener('pagehide', cancel);
    window.removeEventListener('app-page-leaving', cancel);
    if (activeAlternateDurationRequest === controller) activeAlternateDurationRequest = null;
  });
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

function openLoadingModal(containerId, { dialogLabel, modalClass, headingTitle, headingSuffix = '', waitingText, onClose = () => {} }) {
  const container = document.getElementById(containerId);
  if (!container) return null;
  const backdrop = document.createElement('div');
  backdrop.className = 'modal-backdrop';
  const modal = document.createElement('div');
  modal.className = modalClass;
  if (dialogLabel) {
    modal.setAttribute('role', 'dialog');
    modal.setAttribute('aria-label', dialogLabel);
    modal.setAttribute('aria-modal', 'true');
  }
  const head = document.createElement('header');
  head.className = 'modal-head';
  const heading = document.createElement('h3');
  heading.textContent = headingTitle;
  if (headingSuffix) {
    const suffix = document.createElement('span');
    suffix.className = 'muted';
    suffix.textContent = headingSuffix;
    heading.append(document.createTextNode(' '), suffix);
  }
  const closeBtn = document.createElement('button');
  closeBtn.type = 'button';
  closeBtn.className = 'song-dialog-close';
  closeBtn.setAttribute('aria-label', 'Close');
  const svg = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
  svg.setAttribute('viewBox', '0 0 24 24');
  svg.setAttribute('aria-hidden', 'true');
  const path = document.createElementNS('http://www.w3.org/2000/svg', 'path');
  path.setAttribute('d', 'm6 6 12 12M6 18 18 6');
  svg.append(path);
  closeBtn.append(svg);
  head.append(heading, closeBtn);
  const statusEl = document.createElement('p');
  statusEl.className = 'muted';
  statusEl.setAttribute('role', 'status');
  statusEl.textContent = waitingText;
  modal.append(head, statusEl);
  backdrop.append(modal);
  container.replaceChildren(backdrop);

  let closed = false;
  const close = () => {
    if (closed) return;
    closed = true;
    window.removeEventListener('keydown', onKeyDown);
    if (backdrop.parentNode === container) container.replaceChildren();
    onClose();
  };
  const onKeyDown = event => { if (event.key === 'Escape') close(); };
  backdrop.addEventListener('click', close);
  modal.addEventListener('click', event => event.stopPropagation());
  closeBtn.addEventListener('click', close);
  window.addEventListener('keydown', onKeyDown);

  return {
    isOpen: () => !closed && modal.isConnected,
    fail(message) {
      if (closed || !modal.isConnected) return;
      statusEl.textContent = message;
    },
    fillFromHtml(html) {
      if (closed || !modal.isConnected) return null;
      const doc = new DOMParser().parseFromString(html, 'text/html');
      const serverModal = doc.querySelector('.modal');
      if (!serverModal) return null;
      statusEl.remove();
      const serverHeading = serverModal.querySelector('.modal-head h3');
      if (serverHeading) heading.replaceChildren(...serverHeading.childNodes);
      const bodyNodes = Array.from(serverModal.children).filter(el => !el.matches('.modal-head'));
      for (const node of bodyNodes) {
        const adopted = document.adoptNode(node);
        modal.append(adopted);
        window.Alpine?.initTree(adopted);
        window.htmx?.process(adopted);
      }
      return modal;
    },
    close,
  };
}

function songActions() {
  // Keep DOM nodes and the originating Alpine scope outside reactive data.
  let trigger = null, owner = null, request = 0, lookupStream = null, maintenanceObserver = null;
  let lookupTimer, lookupController, alternatesController = null, similarController = null;
  const stopStream = () => { clearTimeout(lookupTimer); lookupStream?.close(); lookupStream = null; };
  const stopModalLoads = () => {
    alternatesController?.abort(); alternatesController = null;
    similarController?.abort(); similarController = null;
    activeAlternateDurationRequest?.abort(); activeAlternateDurationRequest = null;
  };
  const stopLookup = () => { stopStream(); lookupController?.abort(); lookupController = null; stopModalLoads(); };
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
    async similar() {
      this.closeMenu();
      const pid = this.context.playlist ? owner.pid : this.context.pid;
      const query = pid ? '?pid=' + encodeURIComponent(pid) : '';
      const url = trackUrl(this.song).split('?')[0] + '/similar' + query;
      similarController?.abort();
      const controller = similarController = new AbortController();
      const modal = openLoadingModal('similar-modal', {
        modalClass: 'modal modal-similar',
        headingTitle: `Songs like “${this.song.title || 'this track'}”`,
        waitingText: 'Finding similar songs…',
        onClose: () => { if (similarController === controller) { controller.abort(); similarController = null; } },
      });
      if (!modal) return;
      try {
        const response = await fetch(url, {signal: AbortSignal.any([controller.signal, AbortSignal.timeout(20000)])});
        if (!response.ok) throw new Error('Similar tracks unavailable');
        const html = await response.text();
        if (similarController !== controller || !modal.isOpen()) return;
        if (!modal.fillFromHtml(html)) modal.fail('Similar songs unavailable right now. Try again.');
      } catch (error) {
        if (similarController === controller && !controller.signal.aborted && modal.isOpen()) {
          modal.fail('Similar songs unavailable right now. Try again.');
        }
      } finally {
        if (similarController === controller) similarController = null;
      }
    },
    async findAlternates() {
      this.closeMenu();
      const base = this.song.recording_id
        ? '/track/recording/' + encodeURIComponent(this.song.recording_id) + '/alternates'
        : '/track/' + encodeURIComponent(this.song.video_id) + '/alternates';
      const params = new URLSearchParams();
      if (this.song.title) params.set('title', this.song.title);
      if (this.song.artist) params.set('artist', this.song.artist);
      const query = params.toString();
      const url = base + (query ? '?' + query : '');
      alternatesController?.abort();
      activeAlternateDurationRequest?.abort();
      const controller = alternatesController = new AbortController();
      const modal = openLoadingModal('alternates-modal', {
        dialogLabel: 'Alternate versions',
        modalClass: 'modal modal-wide modal-similar',
        headingTitle: 'Alternate versions',
        headingSuffix: this.song.title ? `· ${this.song.title}` : '',
        waitingText: 'Searching YouTube…',
        onClose: () => {
          if (alternatesController === controller) { controller.abort(); alternatesController = null; }
          activeAlternateDurationRequest?.abort();
        },
      });
      if (!modal) return;
      try {
        const response = await fetch(url, {signal: AbortSignal.any([controller.signal, AbortSignal.timeout(20000)])});
        if (!response.ok) throw new Error('Alternate versions unavailable');
        const html = await response.text();
        if (alternatesController !== controller || !modal.isOpen()) return;
        const mounted = modal.fillFromHtml(html);
        const results = mounted?.querySelector('#alt-results');
        if (results) {
          tcFillAlternateDurations(
            results,
            vid => '/track/alternates/duration?video_id=' + encodeURIComponent(vid),
            () => results.isConnected && modal.isOpen(),
          );
        }
      } catch (error) {
        if (alternatesController === controller && !controller.signal.aborted && modal.isOpen()) {
          modal.fail('Search not completed. Try again.');
        }
      } finally {
        if (alternatesController === controller) alternatesController = null;
      }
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
      const btn = trigger;
      await htmx.ajax('POST', '/recs/mood', { values: {
        keys: JSON.stringify([this.context.mood_key]), dir: direction
      }, swap: 'none' });
      if (target && 'mood' in target) target.mood = direction;
      if (btn) {
        btn.classList.toggle('has-mood-more', direction > 0);
        btn.classList.toggle('has-mood-less', direction < 0);
        btn.dataset.mood = String(direction);
        btn.title = direction > 0 ? 'More actions · More like this is active' :
          direction < 0 ? 'More actions · Less like this is active' : 'More actions';
        const flag = btn.querySelector('.mood-flag');
        if (flag) {
          flag.hidden = direction === 0;
          const flame = flag.querySelector('.mood-flag-flame');
          const less = flag.querySelector('.mood-flag-less');
          if (flame) flame.hidden = !(direction > 0);
          if (less) less.hidden = !(direction < 0);
        }
      }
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
      document.getElementById('alternates-modal')?.replaceChildren();
      document.getElementById('similar-modal')?.replaceChildren();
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
      let data, track, values, pending, confirmed;
      const probeDelays = !acknowledged && closeOnMatch && edit ? [0, 150, 250] : [0];
      for (const delay of probeDelays) {
        if (delay > 0) {
          await new Promise(resolve => setTimeout(resolve, delay));
          if (current !== request) break;
        }
        try {
          data = await this.json('/songs/metadata?' + query);
        } catch (error) {
          if (!edit) throw error;
          data = undefined;
        }
        track = data?.metadata;
        values = metadataValues(track ?? (edit?.song ?? this.song), local);
        pending = Object.fromEntries(Object.entries(edit?.changes ?? {}).filter(([field, value]) =>
          !track || (field === 'genre' ? !data.genre_matches : values[field] !== value)));
        confirmed = Boolean(edit && track && (acknowledged || !Object.keys(pending).length));
        if (!data || confirmed || current !== request) break;
      }
      if (!closeOnMatch && current !== request) return;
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
