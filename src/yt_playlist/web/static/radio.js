/* Home's saved-playlist Radio Session. Playback and additions continue server-side. */
function radioHome(initial = {}) {
  let cached = {};
  let pendingLaunch = null;
  let tuningIntent = null;
  let coverLoad = null;
  let cancelSeedFocus = null;
  try { cached = JSON.parse(sessionStorage.getItem('radio-view') || '{}'); } catch (_) {}
  try {
    const saved = JSON.parse(sessionStorage.getItem('radio-launch'));
    if (saved?.version === 1 && typeof saved.id === 'string' && saved.song &&
        (saved.fromPlaylist ? Number.isInteger(saved.song.id) : typeof (saved.song.key || saved.song.video_id) === 'string')) pendingLaunch = saved;
  } catch (_) {}
  try {
    const saved = JSON.parse(sessionStorage.getItem('radio-tuning'));
    if (saved?.version === 1 && typeof saved.playlistId === 'string' && saved.values &&
        (saved.values.journey == null || typeof saved.values.journey === 'string') &&
        ['comfort', 'theme', 'energy'].every(key => Number.isFinite(saved.values[key]) &&
          saved.values[key] >= 0 && saved.values[key] <= 1)) {
      tuningIntent = {...saved, status: saved.status === 'rejected' ? 'rejected' : 'unconfirmed'};
    }
  } catch (_) {}
  let historyCollapsed = false;
  try { historyCollapsed = sessionStorage.getItem('radio-history-collapsed') === '1'; } catch (_) {}
  // Cached artwork is useful; a cached session is not evidence of playback.
  const state = initial.state || {active: false};
  const seeds = initial.seedMenu && initial.seedMenu !== state.used_seed_menu && initial.seeds?.length
    ? initial.seeds : [];
  return Object.defineProperties({
    state, seeds, visible: false, loading: !seeds.length, busy: false, resolving: !!state.resolving,
    historyCollapsed,
    playback: globalThis.window?.playbackController?.state?.(),
    bridgeStatus: globalThis.window?.playbackStatus?.snapshot || null,
    loaded: !!seeds.length, seedRequest: null,
    playlistKey: '', playlistSessionId: null, destroyed: false,
    playlistRequest: null,
    busyAction: '', seedMenu: seeds.length ? initial.seedMenu : null,
    seenMenu: null, recordedMenu: null, currentVideo: null,
    recordCoverUrl: '',
    launchSong: pendingLaunch?.song || initial.launchPlaylist || (state.active && state.starting ? state.tracks?.[0] || {} : null),
    launchPlaylist: initial.launchPlaylist || null,
    launchPreviousId: pendingLaunch?.previousId ?? null,
    launchAttempt: pendingLaunch?.id || null,
    launchRequest: pendingLaunch?.request || null,
    launchUncertain: !!pendingLaunch,
    launchSerial: 0,
    recoverySong: pendingLaunch?.song || null,
    recoveryFromPlaylist: pendingLaunch?.fromPlaylist || false,
    selectedSlot: null, switchChoice: null, switchSending: false, switchSerial: 0, pendingSong: null,
    hoveredSlot: null, focusedSlot: null,
    tuningDraft: {comfort: 50, theme: 50, energy: 50}, tuningJourney: '', tuningBusy: false, tuningIntent, tuningSerial: 0,
    tuningAxes: [
      {key: 'comfort', low: 'Discovery', high: 'Comfort', color: 'var(--radio-queue-1)'},
      {key: 'theme', low: 'Eclectic', high: 'Themed', color: 'var(--radio-queue-2)'},
      {key: 'energy', low: 'Chill', high: 'Full On', color: 'var(--radio-queue-3)'},
    ],
    get currentEntry() {
      const playback = this.bridgeStatus || globalThis.window?.playbackStatus?.snapshot;
      const entry = this.playback?.entry?.source === 'local' ? this.playback.entry :
        playback?.connected && playback.now_playing?.queue_entry;
      return entry && this.state.episode_id != null && entry.radio?.episode_id === this.state.episode_id ? entry : null;
    },
    get recordTrack() {
      const entry = this.currentEntry;
      return entry
        ? {...entry, thumbnail: entry.thumbnail, key: entry.recordingKey}
        : this.state.tracks?.[Math.max(0, this.state.position)] || this.state.history?.at(-1);
    },
    get recordCover() {
      const cover = this.recordTrack?.thumbnail;
      if (!cover) return '';
      // The record is larger than a table thumbnail. Request the selected track's own image
      // at display size, preserving its identity.
      try {
        const url = new URL(cover, location.href);
        if (url.hostname.endsWith('.googleusercontent.com')) {
          url.pathname = url.pathname.replace(/=w\d+-h\d+(?=-|$)/, '=w544-h544');
        }
        return url.href;
      } catch (_) { return ''; }
    },
    get recordCoverIdentity() {
      return JSON.stringify([this.state.active ? this.sessionId() : null,
        this.recordTrack?.key || this.recordTrack?.video_id, this.recordTrack?.thumbnail, this.recordCover]);
    },
    syncRecordCover(element) {
      const key = this.recordCoverIdentity;
      if (coverLoad?.key === key) return coverLoad.promise;
      // A replacement SVG reports its own load, including on a cache hit.
      if (element) element.removeAttribute('data-loaded');
      coverLoad?.cancel();
      this.recordCoverUrl = '';
      if (!this.state.active || !this.recordCover || this.destroyed) {
        coverLoad = null;
        return Promise.resolve();
      }
      // An enlarged Google image can fail even when the row's original works.
      // Keep successful fallback artwork across ordinary status/playlist polls.
      const original = new URL(this.recordTrack.thumbnail, location.href).href;
      const candidates = [...new Set([this.recordCover, original])];
      const load = {key, index: 0, image: null, timer: null, url: ''};
      coverLoad = load;
      let resolve;
      load.promise = new Promise(done => { resolve = done; });
      const current = () => !this.destroyed && coverLoad === load && this.recordCoverIdentity === key;
      const cleanup = () => {
        clearTimeout(load.timer);
        if (load.image) load.image.onload = load.image.onerror = null;
      };
      load.cancel = () => { cleanup(); resolve(); };
      load.loaded = element => {
        if (!current() || element.isConnected === false ||
            element.getAttribute('href') !== load.url || this.recordCoverUrl !== load.url) return;
        element.setAttribute('data-loaded', load.url);
        cleanup();
        resolve();
      };
      const next = () => {
        cleanup();
        if (!current()) { resolve(); return; }
        this.recordCoverUrl = '';
        const url = candidates[load.index++];
        load.url = url || '';
        if (!url) { resolve(); return; }
        const image = new Image();
        load.image = image;
        image.referrerPolicy = 'no-referrer';
        image.onload = () => {
          if (load.image !== image) return;
          if (!current()) { load.cancel(); return; }
          if (!image.naturalWidth) { next(); return; }
          // Only expose loaded, current-track artwork. The native SVG load
          // below, rather than this preloader alone, completes preparation.
          this.recordCoverUrl = url;
        };
        const failed = () => { if (load.image === image) next(); };
        image.onerror = failed;
        load.timer = setTimeout(() => {
          if (load.image !== image) return;
          // The last candidate may still arrive later. Stop delaying the
          // session, while retaining its guarded load handler for recovery.
          if (current() && load.index === candidates.length) resolve();
          else next();
        }, 8000);
        image.src = url;
      };
      load.failed = element => {
        if (!current() || element.isConnected === false ||
            element.getAttribute('href') !== load.url || this.recordCoverUrl !== load.url) return;
        element.removeAttribute('data-loaded');
        next();
      };
      next();
      return load.promise;
    },
    recordCoverLoaded(element) { coverLoad?.loaded(element); },
    recordCoverError(element) { coverLoad?.failed(element); },
    syncRecordPlayback(data) {
      if (data !== undefined) this.bridgeStatus = data;
      this.markPlayingRow(this.state);
      this.syncArtworkMotion();
    },
    isPendingBranch(branch) {
      return this.pendingSong?.slot === branch.slot && !this.pendingSong.failed;
    },
    isPendingSong(branch, song) {
      return this.isPendingBranch(branch) && this.pendingSong.videoId === this.songId(song);
    },
    isSkippingSong(branch, song) {
      return this.isPendingBranch(branch) && this.pendingSong.skipped.includes(this.songId(song));
    },
    get streamsPending() {
      return this.state.active && !this.sessionStarting && !this.state.directions?.length;
    },
    get directionExposure() {
      const menuId = this.state.menu_id;
      return menuId && (this.state.directions?.some(branch => branch.filling) ? `${menuId}:heads` : menuId);
    },
    get displayDirections() {
      if (this.streamsPending) {
        const upcoming = (this.state.tracks || []).slice(Math.max(0, this.state.position ?? 0) + 1);
        return Array.from({length: 4}, (_, slot) => ({slot, active: slot === this.activeSlot, preparing: true,
          tracks: slot === this.activeSlot ? upcoming : []}));
      }
      const pending = this.pendingSong;
      return (this.state.directions || []).map(branch => {
        if (branch.slot !== pending?.slot) return branch;
        // Keep the skip preview visible until playback catches up with a queue
        // refresh that has already removed those rows from the offered stream.
        const prefix = new Set(pending.preview.map(song => this.songId(song)));
        return {...branch, tracks: [...pending.preview, ...branch.tracks.filter(song => !prefix.has(this.songId(song)))]};
      });
    },
    songAvailable(branch, song) {
      return (this.pendingSong?.accepted && this.pendingSong.failed &&
        this.pendingSong.slot === branch.slot && this.pendingSong.videoId === this.songId(song)) ||
        this.state.directions?.some(current => current.slot === branch.slot &&
        current.tracks.some(track => this.songId(track) === this.songId(song)));
    },
    openTuning() {
      if (!this.growth?.vibes_access) this.$dispatch('home-vibes-access-request');
      const values = this.tuningIntent?.playlistId === this.sessionId()
        ? this.tuningIntent.values : this.state.tuning || {comfort: .5, theme: .5, energy: .5};
      this.tuningDraft = Object.fromEntries(this.tuningAxes.map(({key}) => [key, Math.round(values[key] * 100)]));
      this.tuningJourney = values.journey || '';
      this.$refs.tuningDialog.showModal();
    },
    resetTuning() {
      this.tuningDraft = {comfort: 50, theme: 50, energy: 50};
      this.tuningJourney = '';
    },
    saveTuningIntent() {
      try {
        if (this.tuningIntent) sessionStorage.setItem('radio-tuning', JSON.stringify({version: 1, ...this.tuningIntent}));
        else sessionStorage.removeItem('radio-tuning');
      } catch (_) {}
    },
    get tuningWorking() {
      return this.state.active && this.tuningBusy;
    },
    get tuningMessage() {
      if (this.tuningWorking) return 'Tuning your future songs…';
      if (!this.tuningIntent) return '';
      if (this.tuningIntent.reason === 'energy_locked') return 'Energy tuning is available after Vibes unlocks. Your settings are kept here.';
      return this.tuningIntent.status === 'rejected'
        ? 'These settings were not applied. Your values are kept here to adjust or apply again.'
        : 'These settings are not confirmed yet. Your values are kept here while the session catches up.';
    },
    async applyTuning() {
      if (this.tuningBusy) return;
      const intent = {id: crypto.randomUUID(), playlistId: this.sessionId(), status: 'pending',
        values: Object.fromEntries(Object.entries(this.tuningDraft).map(([key, value]) => [key, value / 100]))};
      if (this.tuningJourney || this.state.tuning?.journey || this.tuningIntent?.values.journey)
        intent.values.journey = this.tuningJourney || null;
      this.tuningIntent = intent;
      this.saveTuningIntent();
      ++this.tuningSerial;
      this.tuningBusy = true;
      this.$refs.tuningDialog.close();
      try {
        const result = await this.json('tune', {method: 'POST', headers: {'Content-Type': 'application/json',
          'X-Radio-Tuning-Client': 'close-and-regenerate-v3'},
          body: JSON.stringify(intent.values)});
        if (this.destroyed || this.tuningIntent?.id !== intent.id) return;
        if (typeof result.ok !== 'boolean') throw new Error('Missing tuning receipt');
        this.tuningIntent = {...intent, status: result.ok ? 'unconfirmed' : 'rejected', reason: result.tune_reason};
        this.saveTuningIntent();
      } catch (error) {
        console.debug('[Radio] tuning deferred', error);
        if (!this.destroyed && this.tuningIntent?.id === intent.id) {
          this.tuningIntent = {...intent, status: 'unconfirmed'};
          this.saveTuningIntent();
        }
      } finally {
        this.tuningBusy = false;
      }
    },
    get activeSlot() { return this.state.directions?.find(branch => branch.active)?.slot ?? this.state.active_slot ?? 0; },
    get previewSlot() { return this.hoveredSlot ?? this.focusedSlot; },
    get connectedSlot() { return this.previewSlot ?? this.selectedSlot ?? this.activeSlot; },
    queueColor(slot) { return `var(--radio-queue-${slot % 4})`; },
    get playbackPaused() {
      if (this.playback?.entry?.source === 'local') {
        return this.playback.paused === true;
      }
      const status = this.bridgeStatus || globalThis.window?.playbackStatus?.snapshot;
      if (!status) return false;
      if (status.connected === false) return true;
      const np = status.now_playing;
      if (!np) return false;
      if (np.paused === true) return true;
      const track = this.recordTrack;
      const sameTrack = track && (
        (np.recording_id != null && (
          np.recording_id === (track.recordingId ?? track.recording_id) ||
          np.recording_id === track.actualRecordingId)) ||
        (np.video_id && np.video_id === (track.videoId ?? track.video_id))
      );
      if (np.source?.kind && np.source.kind !== 'radio' && !sameTrack) {
        return true;
      }
      return false;
    },
    /** @returns {RadioArtworkView} */
    get artworkView() {
      const host = this;
      return {
        playlistId: this.state.active ? this.state.playlist_id : null,
        get recordingId() {
          const track = host.recordTrack;
          return track?.recordingId ?? track?.recording_id;
        },
        get liveRecordingId() {
          const track = host.recordTrack;
          return track?.actualRecordingId ?? track?.recordingId ?? track?.recording_id;
        },
        get timeline() {
          const {tracks, position, episode_id} = host.state;
          const track = host.recordTrack;
          if (!track) return null;
          // Local progress advances inside the controller between state
          // publications. Read the current playhead when the queue changes.
          const player = globalThis.window?.playbackController?.state?.() ?? host.playback;
          const current = episode_id != null && player?.entry?.radio?.episode_id === episode_id &&
            player.entry.recordingId === this.recordingId;
          const local = current && player.entry.source === 'local';
          const progress = local ? player : globalThis.window?.playbackStatus?.progress?.();
          const queued = tracks?.[position];
          const aligned = queued?.recording_id === this.recordingId;
          const duration = progress?.duration || track.duration || (aligned && queued?.duration);
          const video = track.videoId ?? track.video_id;
          if (!(duration > 0) || !Number.isFinite(progress?.position) ||
              (!local && video && progress.videoId !== video)) return null;
          // Use the committed order even when a different stream is previewed.
          const scheduled = aligned && tracks?.[position + 1];
          const next = current && player.upNext?.[0];
          const nextId = next?.recordingId ?? scheduled?.recording_id;
          return {position: progress.position, duration, nextId,
            nextDuration: next?.duration || (scheduled?.recording_id === nextId ? scheduled?.duration : null)};
        },
        visible: this.visible,
        moving: this.state.active && !this.sessionStarting && !this.destroyed && !this.playbackPaused,
        connectedSlot: this.connectedSlot,
        directionCount: this.state.directions?.length || 4,
      };
    },
    sessionId(state = this.state) { return state.playlist_id || state.local_id; },
    get sessionStarting() { return !!(this.state.starting && this.playlistSessionId !== this.sessionId()); },
    get preparingSession() { return !!(this.state.active && this.sessionId() && this.playlistSessionId !== this.sessionId()); },
    get restoring() { return (this.resolving || this.preparingSession) && !this.launchSong && !this.sessionStarting && this.busyAction !== 'start'; },
    get launching() { return this.resolving || this.launchUncertain || this.busyAction === 'start' || !!this.launchSong || (this.state.active && this.sessionStarting) || this.preparingSession; },
    get showSeeds() { return !this.state.active && !this.launching; },
    songId(song) { return song.key; },
    syncPlayback(playback) {
      this.playback = playback;
      if (playback?.entry?.radio?.episode_id === this.state.episode_id &&
          this.pendingSong?.videoId === playback.entry.recordingKey &&
          playback.paused === false && !playback.starting) this.pendingSong = null;
      this.markPlayingRow(this.state);
      this.syncArtworkMotion();
    },
    get visibleSeeds() { return this.seeds; },
    get launchTracks() {
      const pending = this.busyAction === 'start' || this.launchSong;
      const established = !pending || (this.state.active && this.sessionId() !== this.launchPreviousId);
      const tracks = [this.launchSong, ...(this.launchPlaylist?.tracks || []),
        ...(established ? (this.state.tracks || []).slice(0, 8) : [])].filter(song => song?.key || song?.video_id);
      return tracks.filter((song, index) => tracks.findIndex(t => (t.key || t.video_id) === (song.key || song.video_id)) === index).slice(0, 8);
    },
    historyIds(state) {
      return (state.history || (state.tracks || []).slice(0, state.history_count || 0))
        .map(t => t.key);
    },
    tableKey(state) {
      return JSON.stringify([this.sessionId(state), state.metadata_revision || 0, this.historyIds(state)]);
    },
    playlistMatches(state, root = this.$refs.playlist) {
      return !!root?.querySelector('table') && JSON.stringify(
        Array.from(root.querySelectorAll('tr[data-vid]'), row => row.dataset.recordingKey)
      ) === JSON.stringify(this.historyIds(state));
    },
    prepareSession() {
      const state = this.state, sessionId = this.sessionId(state);
      if (this.destroyed || this.resolving || !state.active || this.sessionStarting || !sessionId ||
          this.playlistSessionId === sessionId) return;
      if ((state.position >= 0 && this.streamsPending) ||
          (this.playlistKey === this.tableKey(state) && this.playlistMatches(state))) {
        this.playlistSessionId = sessionId;
      }
    },
    applyState(state) {
      if (this.seedMenu && this.seedMenu === state.used_seed_menu) {
        this.seeds = [];
        this.seedMenu = null;
        this.loaded = false;
      }
      const changed = (state.directions || []).filter(branch => {
        const old = this.state.directions?.find(previous => previous.slot === branch.slot);
        return old && old.id !== branch.id;
      }).map(branch => branch.slot);
      const tuning = this.tuningIntent;
      const sessionId = this.sessionId(state);
      // Committed values, a different session, or Stop settle an uncertain
      // tuning request. Provider output has no role in this app command.
      if (tuning && !state.resolving && (state.stopped === true ||
          (sessionId && sessionId !== tuning.playlistId) ||
          (sessionId === tuning.playlistId &&
            Object.keys(tuning.values).every(key => (state.tuning?.[key] ?? null) === tuning.values[key])))) {
        this.tuningIntent = null;
        this.saveTuningIntent();
        this.$refs.tuningDialog?.close();
      }
      if (!state.active || state.playlist_id !== this.state.playlist_id) {
        this.selectedSlot = null;
        if (state.stopped || state.playlist_id !== this.state.playlist_id) this.playlistSessionId = null;
        this.currentVideo = null;
        this.pendingSong = null;
      }
      if (state.playlist_id !== this.state.playlist_id) {
        this.playlistKey = '';
        this.$refs.playlist.replaceChildren();
      }
      if (this.pendingSong?.accepted && state.selection_error) this.pendingSong = null;
      this.state = state;
      if (state.active) cancelSeedFocus?.();
      this.resolving = !!state.resolving;
      if (state.active && this.sessionStarting && !this.launchSong) this.launchSong = state.tracks?.[0] || {};
      this.finishLaunch();
      this.prepareSession();
      this.publishSessionState();
      this.syncArtworkMotion();
      this.animateQueues(changed.filter(slot => slot !== this.pendingSong?.slot));
    },
    publishSessionState() {
      this.$dispatch('radio-session-state', {active: !!this.state.active, starting: this.sessionStarting,
        playlist: this.state.playlist_id || null});
    },
    finishLaunch() {
      if ((!this.launchSong && !this.launchUncertain) || this.busyAction === 'start' || this.resolving) return;
      // Only the application launch receipt settles an interrupted request.
      // Now Playing and an unrelated/older status snapshot cannot finish it.
      if (this.launchUncertain) return;
      if (!this.state.active) {
        console.debug('[Radio] launch returned to song choices', this.state.error);
        this.clearLaunch();
      } else if (this.sessionId() && !this.state.starting) {
        this.playlistSessionId = this.sessionId();
        this.clearLaunch();
      }
    },
    rememberLaunch() {
      try { sessionStorage.setItem('radio-launch', JSON.stringify({version: 1,
        id: this.launchAttempt, song: this.recoverySong, fromPlaylist: this.recoveryFromPlaylist,
        previousId: this.launchPreviousId, request: this.launchRequest})); } catch (_) {}
    },
    clearLaunch() {
      try {
        const saved = JSON.parse(sessionStorage.getItem('radio-launch'));
        if (saved?.id === this.launchAttempt) sessionStorage.removeItem('radio-launch');
      } catch (_) {}
      this.launchAttempt = null;
      this.launchRequest = null;
      this.launchUncertain = false;
      this.launchSong = null;
      this.launchPlaylist = null;
    },
    deferLaunch() {
      this.launchUncertain = true;
      this.launchSong ||= this.recoverySong;
    },
    init() {
      this.syncRecordPlayback(globalThis.window?.playbackStatus?.snapshot);
      this.initArtwork();
      this.publishSessionState();
      const url = new URL(location.href);
      if (url.searchParams.has('radio_playlist')) {
        url.searchParams.delete('radio_playlist');
        history.replaceState(null, '', url.pathname + url.search + url.hash);
      }
      // A live status update can clear the launch display before the next tick.
      const playlist = this.launchPlaylist;
      if (playlist) {
        this.$nextTick(() => this.start(playlist, true));
        return;
      }
      this.$nextTick(() => {
        if (this.destroyed || !this.state.active) return;
        const key = this.tableKey(this.state);
        if (this.playlistMatches(this.state)) this.playlistKey = key;
        else if (cached.playlistVersion === 2 && cached.playlistKey === key && cached.playlistHtml) {
          htmx.swap(this.$refs.playlist, cached.playlistHtml, {swapStyle: 'innerHTML'},
            {eventInfo: {target: this.$refs.playlist}});
          if (this.playlistMatches(this.state)) this.playlistKey = key;
        }
        this.$refs.playlist.querySelector('.radio-history-space')?.removeAttribute('data-layout');
        this.prepareSession();
        this.fitSpace();
      });
      // The visible Radio panel refreshes its offer in setVisible(). A hidden
      // panel on the unlock map must not start another preparation request.
    },
    cacheView(playlistHtml) {
      // Cache the response once, without live controls, animations or playback curves.
      try { sessionStorage.setItem('radio-view', JSON.stringify({playlistVersion: 2, playlistKey: this.playlistKey,
        playlistHtml})); }
      catch (_) {}
    },
    async loadSeeds() {
      if (!this.visible || this.state.active || this.seedRequest || this.loaded) return;
      const controller = new AbortController();
      this.seedRequest = controller;
      try {
        const offer = await this.json('seeds', {
          signal: AbortSignal.any([controller.signal, AbortSignal.timeout(20000)]),
        });
        if (this.destroyed || controller.signal.aborted || this.state.active) return;
        if (!offer.menu_id || !offer.tracks?.length || offer.menu_id === this.state.used_seed_menu) return;
        this.seeds = offer.tracks;
        this.seedMenu = offer.menu_id;
        this.loaded = true;
        this.$nextTick(() => { this.fitSpace(); document.dispatchEvent(new Event('listening-options')); });
      } catch (error) {
        if (!controller.signal.aborted) {
          console.debug('[Radio] seed refresh deferred', error);
        }
      } finally { this.seedRequest = null; this.loading = false; }
    },
    setVisible(value) {
      if (this.visible === value) return;
      this.visible = value;
      this.syncArtworkMotion();
      if (value) {
        this.$nextTick(() => { this.fitSpace(); document.dispatchEvent(new Event('listening-options')); });
        globalThis.window?.playbackStatus?.subscribeRadio?.(true);
        this.loadSeeds();
      }
      else {
        globalThis.window?.playbackStatus?.subscribeRadio?.(false);
        this.seedRequest?.abort();
        cancelSeedFocus?.();
      }
    },
    destroy() {
      this.destroyed = true;
      globalThis.window?.playbackStatus?.subscribeRadio?.(false);
      this.seedRequest?.abort();
      this.playlistRequest?.controller.abort();
      coverLoad?.cancel();
      cancelSeedFocus?.();
      this.destroyArtwork();
    },
    async json(path, options) {
      // Recording starts and selections return entries for the shared player.
      // Keep its current audio until acceptance; preparing a replacement or
      // receiving a stale/lost reply must not clear the playing or paused queue.
      const response = await fetch('/radio/' + path, {signal: AbortSignal.timeout(8000), ...options});
      if (!response.ok) throw new Error('Could not reach Radio. Try again.');
      return response.json();
    },
    updateHistory(history, incoming) {
      const scroller = history.closest('.radio-track-scroll');
      const follow = scroller.scrollHeight - scroller.clientHeight - scroller.scrollTop <= 1;
      // History is ordered by play, including returns to the same song. A recording
      // or queue position alone cannot identify which occurrence to update.
      const rows = Array.from(incoming.rows);
      rows.forEach((next, index) => {
        const row = history.rows[index];
        if (!row) {
          next.classList.add('radio-added');
          next.addEventListener('transitionend', () => next.classList.remove('radio-added'), {once: true});
          history.append(next);
        } else {
          for (const key of ['recordingKey', 'recordingId', 'vid']) {
            if (row.dataset[key] !== next.dataset[key]) row.dataset[key] = next.dataset[key];
          }
          this.updateHistoryCells(row, next);
        }
      });
      while (history.rows.length > rows.length) history.deleteRow(-1);
      this.layoutHistory(follow);
    },
    updateHistoryCells(row, next) {
      for (const [index, cell] of Array.from(next.cells).entries()) {
        const current = row.cells[index];
        if (current.isEqualNode(cell)) continue;
        // Ratings and menu visibility also change locally. Preserve those controls
        // when the server data they were initialized with hasn't changed.
        if (cell.classList.contains('liked-col')) {
          if (cell.getAttribute('x-data') !== current.getAttribute('x-data')) current.replaceWith(cell);
          continue;
        }
        // Keep keyboard focus and open menus through title and replay-position edits.
        const button = current.querySelector('.pl-play, .song-menu-trigger');
        const fresh = cell.querySelector('.pl-play, .song-menu-trigger');
        if (!button || !fresh || current.querySelector('img')?.getAttribute('src') !==
                                 cell.querySelector('img')?.getAttribute('src')) {
          current.replaceWith(cell);
          continue;
        }
        for (const name of ['data-song', 'data-song-context', 'aria-label', 'title', 'disabled', 'data-radio-position']) {
          const value = fresh.getAttribute(name);
          if (button.getAttribute(name) === value) continue;
          if (value === null) button.removeAttribute(name);
          else button.setAttribute(name, value);
        }
      }
    },
    async refreshPlaylist(state) {
      const key = this.tableKey(state);
      if (!state.active || !this.sessionId(state) || key === this.playlistKey ||
          key === this.playlistRequest?.key) return;
      this.playlistRequest?.controller.abort();
      const controller = new AbortController();
      this.playlistRequest = {key, controller};
      try {
        const response = await fetch('/radio/playlist', {
          signal: AbortSignal.any([controller.signal, AbortSignal.timeout(8000)]),
        });
        if (!response.ok) throw new Error('Could not load the session playlist.');
        const html = await response.text();
        if (this.destroyed || controller.signal.aborted || !this.state.active || key !== this.tableKey(this.state)) return;
        const template = document.createElement('template');
        template.innerHTML = html;
        if (!this.playlistMatches(state, template.content)) return;
        const history = this.$refs.playlist.querySelector('.radio-history');
        if (history) {
          this.updateHistory(history, template.content.querySelector('.radio-history'));
        } else {
          htmx.swap(this.$refs.playlist, html, {swapStyle: 'innerHTML'},
            {eventInfo: {target: this.$refs.playlist}});
        }
        this.playlistKey = key;
        this.cacheView(html);
        this.$nextTick(() => {
          if (this.destroyed) return;
          this.prepareSession();
          this.fitSpace();
          this.markPlayingRow(this.state);
        });
      } catch (error) {
        if (!controller.signal.aborted) console.debug('[Radio] history refresh deferred', error);
      } finally {
        if (this.playlistRequest?.controller === controller) this.playlistRequest = null;
      }
    },
    toggleHistoryCollapsed() {
      this.historyCollapsed = !this.historyCollapsed;
      try { sessionStorage.setItem('radio-history-collapsed', this.historyCollapsed ? '1' : '0'); } catch (_) {}
      this.$nextTick(() => {
        if (this.destroyed) return;
        this.fitSpace();
        if (!this.artworkRunning) this.drawWaves();
      });
    },
    markPlayingRow(state) {
      const playlist = this.$refs.playlist;
      if (this.destroyed || !playlist?.isConnected) return;
      const entry = this.currentEntry;
      const current = entry?.recordingKey;
      const liveId = entry?.actualRecordingId;
      const rows = Array.from(playlist.querySelectorAll('tr[data-vid]'));
      const playing = rows.findLast(row => row.dataset.recordingKey === current);
      rows.forEach(row => {
        const on = row === playing;
        row.classList.toggle('radio-playing', on);
        if (on && liveId && liveId !== Number(row.dataset.recordingId)) {
          row.dataset.liveRecordingId = String(liveId);
        } else {
          delete row.dataset.liveRecordingId;
        }
        if (on) row.setAttribute('aria-current', 'true');
        else row.removeAttribute('aria-current');
      });
      if (current) this.currentVideo = current;
    },
    async recoverLaunch() {
      if (!this.launchUncertain || !this.launchAttempt || this.busy || this.state.starting) return;
      const launchId = this.launchAttempt;
      try {
        const result = await window.playbackController.reconcileRadioLaunch(launchId, this.launchRequest);
        if (this.destroyed || this.busy || this.launchAttempt !== launchId || result.pending) return;
        if (!result.ok) this.clearLaunch();
        else {
          this.launchUncertain = false;
          this.finishLaunch();
        }
      } catch (error) {
        console.debug('[Radio] launch receipt unavailable', error);
      }
    },
    receiveState(state) {
      if (this.destroyed || !this.visible) return;
      this.applyState(state);
      this.recoverLaunch();
      if (!this.loaded && !state.active) this.loadSeeds();
      this.loading = false;
      this.refreshPlaylist(state);
      this.$nextTick(() => {
        if (this.destroyed) return;
        this.prepareSession();
        this.fitSpace();
        this.markPlayingRow(state);
        const exposure = this.directionExposure;
        if (this.visible && this.state.active && exposure && this.seenMenu !== exposure) {
          this.seenMenu = exposure;
          this.json('seen', {method: 'POST', headers: {'Content-Type': 'application/json'},
            body: JSON.stringify({menu_id: this.state.menu_id})}).then(result => {
              if (!result.ok) throw new Error('Stream menu changed');
              if (this.destroyed || this.seenMenu !== exposure) return;
              this.recordedMenu = exposure;
              this.$nextTick(() => document.dispatchEvent(new Event('listening-options')));
            }).catch(() => {
              if (this.seenMenu === exposure) this.seenMenu = null;
            });
        }
      });
    },
    focusSeedWhenReady(previousFocus) {
      cancelSeedFocus?.();
      const seeds = this.$refs.seeds;
      if (!seeds || !this.visible || !this.showSeeds) return;
      const focus = () => {
        const active = document.activeElement;
        if (!this.showSeeds || (active !== previousFocus && active !== document.body)) {
          cancelSeedFocus();
          return;
        }
        const seed = seeds.querySelector('.radio-seed-start:enabled');
        if (seed?.checkVisibility({visibilityProperty: true})) {
          cancelSeedFocus();
          seed.focus();
        }
      };
      // Alpine can reveal the grid after the tick that clears the launch.
      const observer = new MutationObserver(focus);
      cancelSeedFocus = () => {
        observer.disconnect();
        document.removeEventListener('focusin', focus);
        cancelSeedFocus = null;
      };
      observer.observe(seeds, {subtree: true, childList: true, attributes: true,
        attributeFilter: ['style', 'disabled']});
      document.addEventListener('focusin', focus);
      focus();
    },
    async cancelUnconfirmedLaunch() {
      const launchId = this.launchAttempt;
      this.busy = true;
      try {
        const state = await window.playbackController.cancelRadioLaunch(launchId);
        if (this.destroyed || this.launchAttempt !== launchId) return false;
        if (state?.ok !== true || typeof state.active !== 'boolean') throw new Error('Missing Radio stop receipt');
        this.clearLaunch();
        return true;
      } catch (error) {
        console.debug('[Radio] end attempt not confirmed', error);
        return false;
      } finally {
        this.busy = false;
      }
    },
    async start(song, fromPlaylist = false) {
      if (this.busy || this.destroyed) return;
      const clickedMenu = this.seedMenu;
      const previousFocus = document.activeElement;
      const sameSelection = this.recoveryFromPlaylist === fromPlaylist &&
        (fromPlaylist ? this.recoverySong?.id === song.id : this.recoverySong?.key === song.key);
      const retry = this.launchUncertain && sameSelection;
      if (this.launchUncertain && !retry && !await this.cancelUnconfirmedLaunch()) {
        return;
      }
      cancelSeedFocus?.();
      const clickedAt = Date.now();
      const serial = ++this.launchSerial;
      if (!retry) {
        this.launchPreviousId = this.sessionId() ?? null;
        this.launchAttempt = crypto.randomUUID();
        this.launchRequest = null;
      }
      if (!this.launchRequest) {
        const now = new Date(clickedAt);
        const localDate = [now.getFullYear(), String(now.getMonth() + 1).padStart(2, '0'),
                           String(now.getDate()).padStart(2, '0')].join('-');
        this.launchRequest = {...(fromPlaylist ? {playlist_id: song.id} : {recording_key: song.key, menu_id: clickedMenu}),
                              local_date: localDate};
      }
      this.launchPlaylist = fromPlaylist ? song : null;
      this.launchSong = song;
      this.launchUncertain = false;
      this.recoverySong = {...song}; this.recoveryFromPlaylist = fromPlaylist;
      // Preserve the request across reloads so a retry can only use its original launch ID.
      this.rememberLaunch();
      this.busy = true; this.busyAction = 'start';
      this.$nextTick(() => this.fitSpace());
      try {
        // Recovery reads the original job. Neither an interrupted response nor
        // a second click on its song replays audio or resubmits preparation.
        const result = await (retry ? window.playbackController.reconcileRadioLaunch(this.launchAttempt, this.launchRequest) :
          window.playbackController.startRadio({
            ...this.launchRequest, launch_id: this.launchAttempt, clicked_at_ms: clickedAt}));
        if (this.destroyed || serial !== this.launchSerial) return;
        if (result?.pending === true || result?.launch_outcome === 'uncertain') {
          this.deferLaunch();
          return;
        }
        if (typeof result?.ok !== 'boolean') throw new Error('Missing Radio start receipt');
        if (!result.ok) {
          console.debug('[Radio] launch returned to song choices', result.reason);
          this.clearLaunch();
          if (result.refresh_seeds && this.seedMenu === clickedMenu) {
            this.seeds = this.seeds.filter(track => track.key !== song.key);
            this.loaded = false;
            this.loadSeeds();
          }
          return;
        }
      } catch (error) {
        if (this.destroyed || serial !== this.launchSerial) return;
        console.debug('[Radio] launch request interrupted', error);
        this.deferLaunch();
        this.$nextTick(() => this.fitSpace());
      } finally {
        if (!this.destroyed && serial === this.launchSerial) {
          this.busy = false;
          this.busyAction = '';
          this.finishLaunch();
          if (this.showSeeds) this.focusSeedWhenReady(previousFocus);
          if (this.launchUncertain) await this.recoverLaunch();
        }
      }
    },
    async requestHistory(position, episode = this.state.episode_id) {
      const result = await this.json('resume', {method: 'POST', signal: AbortSignal.timeout(8000),
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({playlist_id: this.state.playlist_id, episode_id: episode, position})});
      return result.ok && result.entries?.length && this.state.episode_id === episode ? result : null;
    },
    async playHistory(event) {
      const button = event.target.closest('[data-radio-position]');
      if (!button) return;
      const position = Number(button.dataset.radioPosition);
      const episode = this.state.episode_id;
      try {
        const result = await this.requestHistory(position, episode);
        if (result) await window.playbackController.play(result.entries);
      } catch (error) { console.debug('[Radio] history playback deferred', error); }
    },
    select(branch, song = null) {
      if (this.busy || branch.preparing || !this.state.active ||
          (!song && branch.slot === (this.selectedSlot ?? this.activeSlot))) return;
      // Static assets can update while the running server still only supports
      // direction selection, which would silently ignore the requested song.
      if (song && this.state.can_play_songs !== true) {
        console.debug('[Radio] song selection unsupported by the current capability response');
        return;
      }
      this.selectedSlot = branch.slot;
      this.switchChoice = {proposal_id: branch.id, menu_id: this.state.menu_id,
        slot: branch.slot, playlistId: this.state.playlist_id, leadId: branch.tracks[0] && this.songId(branch.tracks[0]),
        ...(song ? {recording_key: song.key} : {}),
        serial: ++this.switchSerial, tuningSerial: this.tuningSerial};
      this.pendingSong = song ? {videoId: this.songId(song), title: song.title, artist: song.artist,
        slot: branch.slot, playlistId: this.state.playlist_id, serial: this.switchSerial, accepted: false,
        preview: branch.tracks.slice(0, branch.tracks.findIndex(track => this.songId(track) === this.songId(song)) + 1),
        skipped: branch.tracks.slice(0, branch.tracks.findIndex(track => this.songId(track) === this.songId(song)))
          .map(track => this.songId(track))} : null;
      this.syncArtworkMotion();
      this.sendSelection();
    },
    async requestSelection(choice) {
      // Retry only an explicit stale rejection, never an uncertain delivery.
      // A regenerated proposal can still show the same stream lead or song.
      for (let attempt = 0; attempt < 3; attempt++) {
        if (this.destroyed || choice.serial !== this.switchSerial || choice.tuningSerial !== this.tuningSerial ||
            this.state.playlist_id !== choice.playlistId) return null;
        const result = await this.json('select', {method: 'POST', headers: {'Content-Type': 'application/json'},
          body: JSON.stringify({proposal_id: choice.proposal_id, menu_id: choice.menu_id,
            ...(choice.recording_key ? {recording_key: choice.recording_key} : {})})});
        if (this.destroyed || choice.serial !== this.switchSerial) return null;
        if (result?.ok === true && typeof result.active === 'boolean') return result;
        if (result?.ok !== false || !result.stale) throw new Error(result?.reason || 'Missing selection receipt');
        if (choice.tuningSerial !== this.tuningSerial) return null;
        // The rejection includes the current offer. Use it to retry this
        // choice only. The socket owns the displayed menu.
        const state = result;
        if (!state.active || state.playlist_id !== choice.playlistId) return null;
        const branch = state.directions?.find(branch => branch.slot === choice.slot);
        const selectedSong = choice.recording_key;
        const stillOffered = branch && (selectedSong
          ? branch.tracks.some(song => this.songId(song) === selectedSong)
          : branch.id === choice.proposal_id || (choice.leadId && this.songId(branch.tracks[0]) === choice.leadId));
        if (!stillOffered) {
          // Automatic advancement may have moved the clicked preview song
          // into saved history before the browser received the new menu.
          // Honor that click through the same occurrence-resume path as a
          // history-row Play button, without appending a duplicate recording.
          // Observed history can repeat songs; resume needs the saved queue index.
          const position = selectedSong
            ? (state.tracks || []).findIndex(song => song.key === selectedSong) : -1;
          if (position >= 0) return this.requestHistory(position, state.episode_id);
          console.debug('[Radio] selection disappeared from the refreshed menu', choice.slot);
          return null;
        }
        if (!selectedSong && branch.active) return state;
        choice = {...choice, proposal_id: branch.id, menu_id: state.menu_id};
      }
      console.debug('[Radio] menu kept changing during selection', choice.slot);
      return null;
    },
    async sendSelection() {
      if (this.switchSending) return;
      this.switchSending = true;
      try {
        // Serialize requests and coalesce rapid clicks to the latest choice.
        // The requested card remains interactive while the server settles it.
        while (this.switchChoice) {
          const choice = this.switchChoice;
          this.switchChoice = null;
          const result = await this.requestSelection(choice).catch(error => {
            console.debug('[Radio] selection interrupted', error);
            return null;
          });
          if (this.destroyed || choice.serial !== this.switchSerial) continue;
          this.selectedSlot = null;
          if (this.pendingSong?.serial === choice.serial) {
            if (result) this.pendingSong.accepted = true;
            else this.pendingSong = null;
          }
          // An accepted choice can finish during a newer Apply. Its snapshot
          // must not restore the old tuning and menu.
          if (result && choice.tuningSerial === this.tuningSerial) {
            if (result.entries?.length) {
              const started = await window.playbackController.play(result.entries, 0, () => false);
              if (started === false && this.pendingSong?.serial === choice.serial) {
                this.pendingSong.failed = true;
                this.syncArtworkMotion();
              }
            }
          } else {
            this.syncArtworkMotion();
          }
        }
      } finally {
        this.switchSending = false;
      }
    },
    async newRadio() {
      if (this.busy) return;
      const episode = this.state.episode_id;
      this.switchChoice = null; this.selectedSlot = null; this.pendingSong = null; ++this.switchSerial;
      this.busy = true;
      try {
        const ending = window.playbackController?.radioInterruption?.(episode);
        const state = await this.json('stop', {method: 'POST', signal: AbortSignal.timeout(8000),
          ...(ending ? {headers: {'Content-Type': 'application/json'},
            body: JSON.stringify({episode_id: episode, ...ending})} : {})});
        if (state?.ok !== true || typeof state.active !== 'boolean') throw new Error('Missing Radio stop receipt');
        if (state.ok === true && state.active === false) {
          if (this.playback?.entry?.radio?.episode_id === episode) {
            await window.playbackController.stop();
          }
          this.tuningIntent = null;
          this.saveTuningIntent();
        }
        this.clearLaunch();
      }
      catch (error) {
        console.debug('[Radio] new radio request interrupted', error);
      } finally {
        this.busy = false;
      }
    },
  }, Object.getOwnPropertyDescriptors(radioArtwork()));
}
