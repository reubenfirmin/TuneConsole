/* Embedded TV outlives page content until another player takes over. */
var tvApiPromise;
function loadTvApi() {
  if (window.YT?.Player) return Promise.resolve(window.YT);
  if (tvApiPromise) return tvApiPromise;
  tvApiPromise = new Promise((resolve, reject) => {
    const script = document.createElement('script');
    const previous = window.onYouTubeIframeAPIReady;
    let timer = setTimeout(() => fail(), 12000);
    function fail() { clearTimeout(timer); script.remove(); tvApiPromise = null; reject(new Error('player')); }
    window.onYouTubeIframeAPIReady = () => { clearTimeout(timer); previous?.(); resolve(window.YT); };
    script.src = 'https://www.youtube.com/iframe_api'; script.onerror = fail;
    document.head.append(script);
  });
  return tvApiPromise;
}

function tvHome(maximum = 15) {
  let player = null, launchTimer = null, artTimer = null, progressTimer = null, playerSerial = 0, selectionSerial = 0;
  let readinessTimer = null, readinessRequest = null, readinessFailures = 0, controlsRequest = null;
  let reports = Promise.resolve(), reportedPlay = false, lastTick = 0, lastPos = null, lastPosAt = 0;
  let refillTimer = null, refillSerial = 0, refillRequest = null, entry = 0;
  let ownsPlayback = false, playbackSerial = 0, loadedVideoId = null, releasePending = false, lastPlayerState = null;
  let acquiredAt = null;
  const clock = () => window.performance?.now() ?? Date.now();
  let startedSelection = null;
  let playbackRetries = 0, retryPending = null, startupRejected = false;
  let visualRequest = null, visualTimer = null, visualSerial = 0, visualTarget = null;
  const visualChecked = new Set();
  let viewObserver = null, syncView = null, updateView = null, layoutView = null, visibilityHandler = null;
  let launchId = null, launchAttempts = 0;
  try { launchId = localStorage.getItem('tc-tv-launch'); } catch (_) {}
  let initialTab = null;
  try { initialTab = sessionStorage.getItem('tv_tuning_tab'); } catch (_) {}
  const lengths = [1, 2, 3, 4, 5, 6, 8, 10, 12, 15, 20, 25, 30, 45, 60, 90, 120, 180, 240, 360, 480, 720, null];
  const lengthDraftFor = value => {
    const exact = lengths.indexOf(value);
    return exact >= 0 ? exact : lengths.findIndex(item => item === null || item >= value);
  };
  return {
    items: [], selected: -1, maxMinutes: maximum, lengths, draft: lengthDraftFor(maximum), visible: false,
    ready: false, preparing: false, loading: false, starting: false, connecting: false, playing: false, playerMounted: false,
    playlistId: null, playlistTitle: '', error: '', playerError: '', finished: false,
    paramsTab: ['genres', 'length'].includes(initialTab) ? initialTab : 'genres',
    selectedGenres: [], draftGenres: [], genreOptions: [], genreQuery: '',
    savingParams: false, paramsError: '', resetting: false,
    launchPending: !!launchId,
    stream: '', streamPlaylistId: null, refilling: false, waiting: false, refillError: '', refillAttempts: 0,
    failedVideos: [],
    destroyed: false, failed: [], revealedCount: 0, sessionStarted: false, savedPlaylistOpened: null,
    failedArt: [], seedThumbs: [],
    get generating() { return this.starting || this.connecting || (this.preparing && !this.ready && !this.playerMounted && !this.error && !this.playerError); },
    get launchThumbs() {
      const thumbs = [
        ...this.items.map(item => item?.thumbnail),
        ...this.seedThumbs,
      ].filter(Boolean);
      return [...new Set(thumbs)].slice(0, 9);
    },
    get current() { return this.items[this.selected]; },
    formatLength(minutes) {
      return minutes === null ? 'Unlimited' : minutes < 60 ? minutes + ' min' :
        Math.floor(minutes / 60) + 'h' + (minutes % 60 ? ' ' + minutes % 60 + 'm' : '');
    },
    get savedLengthLabel() { return this.formatLength(this.maxMinutes); },
    get lengthLabel() { return this.formatLength(this.lengths[this.draft]); },
    get lengthDraftChanged() { return this.lengths[this.draft] !== this.maxMinutes; },
    get visibleGenreOptions() {
      const query = this.genreQuery.trim().toLowerCase();
      const tokens = query.split(/[\s-]+/).filter(Boolean);
      return this.genreOptions.filter((genre, index) => query
        ? tokens.every(token => (genre.label || genre.family || '').toLowerCase().includes(token))
        : index < 12 || this.draftGenres.includes(genre.family));
    },
    get genresDirty() {
      const saved = [...this.selectedGenres].sort();
      const draft = [...new Set(this.draftGenres)].sort();
      return saved.length !== draft.length || saved.some((genre, index) => genre !== draft[index]);
    },
    get genreSelectionNote() {
      const count = this.draftGenres.length;
      return count ? count + (count === 1 ? ' genre in TV.' : ' genres in TV.') : 'All genres eligible.';
    },
    get revealed() { return this.items.slice(0, this.revealedCount); },
    get backdrop() {
      const candidates = this.current?.artist_art || [];
      const image = candidates.find(image => !this.failedArt.includes(image));
      if (image) return [image];
      return !this.current?.artist_art_pending && !this.failedArt.includes(this.current?.thumbnail)
        ? [this.current?.thumbnail].filter(Boolean) : [];
    },
    artFailed(image) { this.failedArt = [...this.failedArt.filter(url => url !== image), image].slice(-60); },
    async refreshArtwork() {
      clearTimeout(artTimer);
      const video = this.current;
      if (!video || !this.visible || document.hidden || this.destroyed) return;
      const intent = playbackSerial;
      try {
        const response = await fetch('/home/tv/artwork?' + new URLSearchParams({artist: video.source_artist || video.artist}));
        const data = await response.json();
        if (intent !== playbackSerial || this.current !== video || !this.visible || document.hidden || this.destroyed) return;
        if (response.ok) { video.artist_art = data.images; video.artist_art_pending = data.pending; }
        if (data.pending) artTimer = setTimeout(() => this.refreshArtwork(), 5000);
      } catch (_) {
        if (intent === playbackSerial && this.current === video && this.visible && !document.hidden && !this.destroyed)
          artTimer = setTimeout(() => this.refreshArtwork(), 10000);
      }
    },
    init() {
      const owner = this;
      this.controls = {active: () => ownsPlayback && !!player,
        keepAlive: () => owner.playerMounted || owner.starting || owner.connecting,
        command(action) {
          if (action === 'next') owner.next();
          else if (action === 'pause' && !ownsPlayback && owner.connecting) owner.externalPlayback();
          else if (action === 'pause' || (action === 'toggle' && owner.playing)) player?.pauseVideo();
          else owner.resume();
          return true;
        },
        rated(videoId, status) {
          const item = owner.items.find(item => item.video_id === videoId);
          if (item) item.likeStatus = status;
          if (status === 'DISLIKE' && owner.current?.video_id === videoId) owner.next();
          owner.publish();
        },
        release: () => owner.externalPlayback(),
        observeAudio(data, requestedAt) {
          const audio = data.connected && data.now_playing;
          // A status read begun before takeover, or an older cached heartbeat,
          // cannot undo the confirmed audio pause. A newer native Play can.
          if (ownsPlayback && acquiredAt !== null && audio?.video_id && audio.paused === false
              && !audio.muted && !audio.tab_muted && audio.volume !== 0
              && Number.isFinite(audio.snapshot_age) && audio.snapshot_age >= 0
              && audio.snapshot_age * 1000 < requestedAt - acquiredAt) owner.externalPlayback();
        },
        snapshot: () => ({...owner.current, video_id: owner.current?.video_id, paused: !owner.playing,
          advancing: (player?.getPlayerState?.() ?? lastPlayerState) === 1,
          position: player?.getCurrentTime?.() ?? null,
          duration: player?.getDuration?.() || owner.current?.duration,
          source: {kind: 'tv', title: owner.playlistTitle, url: '/#tv', external: false}})};
      window.tvPlaybackControls = this.controls;
      // Reparenting an iframe reloads it. Keep the entire TV component mounted
      // here, and align it with Home's replaceable placeholder instead.
      let layoutFrame = 0;
      const applyLayout = () => {
        const slot = document.querySelector('.tv-slot');
        if (!this.visible || !slot) return;
        // Read all layout metrics before mutating inline styles to avoid forced reflows.
        const box = slot.getBoundingClientRect();
        const sx = scrollX, sy = scrollY;
        const measuredHeight = this.$el.offsetHeight;
        const left = box.left + sx + 'px';
        const top = box.top + sy + 'px';
        const width = box.width + 'px';
        const elStyle = this.$el.style;
        const widthChanged = elStyle.width !== width;
        if (elStyle.left !== left) elStyle.left = left;
        if (elStyle.top !== top) elStyle.top = top;
        if (widthChanged) {
          elStyle.width = width;
          layoutView();
          return;
        }
        const height = measuredHeight + 'px';
        if (slot.style.height !== height) slot.style.height = height;
      };
      layoutView = () => {
        if (layoutFrame) return;
        layoutFrame = requestAnimationFrame(() => { layoutFrame = 0; applyLayout(); });
      };
      syncView = () => {
        const slot = document.querySelector('.tv-slot');
        const dashboard = slot?.closest('.home-dashboard');
        this.setVisible(!!dashboard && dashboard.dataset.panel === 'tv');
        viewObserver.disconnect();
        viewObserver.observe(this.$el);
        viewObserver.observe(document.body);
        if (slot) viewObserver.observe(slot);
        const main = document.getElementById('app-page');
        if (main) viewObserver.observe(main);
        applyLayout();
      };
      viewObserver = new ResizeObserver(layoutView);
      updateView = () => this.$nextTick(syncView);
      window.addEventListener('app-page-changed', updateView);
      window.addEventListener('hashchange', updateView);
      window.addEventListener('home-area-loaded', updateView);
      window.addEventListener('resize', layoutView);
      window.addEventListener('animationend', layoutView);
      visibilityHandler = () => {
        if (document.hidden) {
          clearTimeout(readinessTimer);
          clearTimeout(artTimer);
          lastPos = null;
          return;
        }
        if (this.visible && !this.destroyed) {
          if (!this.ready && !this.playerMounted && !this.starting && !this.connecting) this.readiness();
          if (this.current?.artist_art_pending) this.refreshArtwork();
        }
      };
      document.addEventListener('visibilitychange', visibilityHandler);
      this.$nextTick(syncView);
    },
    setVisible(value) {
      if (value) {
        const saved = new URLSearchParams(location.search).get('tv_playlist');
        if (saved && saved !== this.savedPlaylistOpened) {
          this.savedPlaylistOpened = saved;
          this.openPlaylist(saved);
        } else if (!saved) this.savedPlaylistOpened = null;
      }
      if (value === this.visible) return;
      this.visible = value;
      if (value) {
        this.readiness();
        if (this.current?.artist_art_pending) this.refreshArtwork();
        this.revealCurrent();
        this.$nextTick(() => requestAnimationFrame(() => this.restoreVideoSurface()));
      } else {
        this.cancelReadiness();
        clearTimeout(artTimer);
        this.$el.style.left = '';
        this.$el.style.top = '';
      }
      this.publish();
    },
    restoreVideoSurface() {
      if (!this.visible || !this.playerMounted || !player || this.destroyed) return;
      const box = this.$refs.player?.getBoundingClientRect();
      if (box?.width > 0 && box.height > 0) {
        try { player.setSize?.(Math.round(box.width), Math.round(box.height)); } catch (_) {}
      }
      const frame = player.getIframe?.();
      if (frame) {
        frame.style.transform = 'translateZ(0)';
        requestAnimationFrame(() => { if (frame.isConnected) frame.style.transform = ''; });
      }
    },
    publish() {
      document.body.classList.toggle('tv-is-playing', this.visible && this.playing);
      window.dispatchEvent(new Event('tv-playback-state'));
    },
    revealCurrent() {
      if (!this.visible) return;
      this.$nextTick(() => {
        const strip = this.$refs.filmstrip, current = strip?.querySelector('[aria-current="true"]');
        if (!current) return;
        const left = current.offsetLeft - strip.offsetLeft;
        const ahead = current.nextElementSibling || current;
        const right = ahead.offsetLeft - strip.offsetLeft + ahead.offsetWidth;
        if (left < strip.scrollLeft) strip.scrollLeft = left;
        else if (right > strip.scrollLeft + strip.clientWidth) strip.scrollLeft = right - strip.clientWidth;
      });
    },
    report(kind, state = '') {
      if (!this.playlistId || !this.current) return;
      const body = new URLSearchParams({kind, state, video_id: this.current.video_id,
        position: player?.getCurrentTime?.() || 0,
        time_zone: Intl.DateTimeFormat().resolvedOptions().timeZone || ''});
      const url = '/home/tv/playlist/' + (this.current.playlist_id || this.playlistId) + '/event';
      reports = reports.catch(() => {}).then(() => fetch(url, {method: 'POST', body, keepalive: true}));
    },
    reportPlay() {
      if (!reportedPlay && ownsPlayback && this.playing && !player?.isMuted?.() && player?.getVolume?.() !== 0) {
        reportedPlay = true; this.report('play');
      }
    },
    cancelReadiness() {
      clearTimeout(readinessTimer);
      if (readinessRequest) {
        readinessRequest.abort();
        readinessRequest = null;
        this.loading = false;
      }
      readinessFailures = 0;
    },
    async readiness() {
      if (!this.visible || document.hidden || this.destroyed || this.playerMounted || this.starting || this.connecting || this.loading) return;
      clearTimeout(readinessTimer);
      const request = readinessRequest = new AbortController();
      this.loading = true;
      try {
        const response = await fetch('/home/tv', {signal: AbortSignal.any([request.signal, AbortSignal.timeout(8000)])});
        if (!response.ok) {
          response.body?.cancel().catch(() => {});
          throw new Error('TV readiness response ' + response.status);
        }
        const data = await response.json();
        if (request !== readinessRequest) return;
        readinessFailures = 0;
        this.applyStatus(data);
        if (!launchId && data.pending_launch) {
          launchId = data.pending_launch;
          try { localStorage.setItem('tc-tv-launch', launchId); } catch (_) {}
          this.launchPending = true;
        }
        this.error = this.launchPending ? 'This TV session is still unconfirmed.' : data.message || '';
        if (!this.ready && this.visible && !document.hidden && !this.destroyed) {
          readinessTimer = setTimeout(() => this.readiness(), 5000);
        }
      } catch (error) {
        if (request !== readinessRequest) return;
        console.debug('[TV] readiness unavailable', error);
        this.preparing = false;
        const delay = Math.min(30000, 2000 * 2 ** Math.min(readinessFailures++, 4));
        if (this.visible && !document.hidden && !this.destroyed) {
          readinessTimer = setTimeout(() => this.readiness(), delay);
        }
      } finally {
        if (request === readinessRequest) {
          readinessRequest = null;
          this.loading = false;
        }
      }
    },
    async start() {
      if (this.starting) return;
      // Keep the last usable player until a replacement playlist is confirmed.
      this.cancelReadiness(); clearTimeout(launchTimer);
      const intent = ++playbackSerial;
      launchId ||= window.crypto?.randomUUID?.() || String(Date.now()) + '-' + Math.random().toString(36).slice(2);
      try { localStorage.setItem('tc-tv-launch', launchId); } catch (_) {}
      launchAttempts = 0;
      this.starting = true; this.error = ''; this.playerError = '';
      return this.generate(intent);
    },
    async generate(intent) {
      if (intent !== playbackSerial || this.destroyed) return;
      try {
        const requestId = launchId;
        const response = await fetch('/home/tv/play', {method: 'POST', signal: AbortSignal.timeout(20000),
          body: new URLSearchParams({request_id: requestId})});
        if (!response.ok) {
          console.debug('[TV] start response unavailable', response.status, await response.text());
          throw new Error('TV start failed');
        }
        const data = await response.json();
        if (intent !== playbackSerial || this.destroyed) return;
        if (response.status === 202) {
          if (data.pending || ++launchAttempts >= 12) {
            this.starting = false; this.launchPending = true;
            this.error = 'This TV session is still unconfirmed.';
            return;
          }
          if (data.message) { this.starting = false; this.error = data.message; return; }
          // An empty or rebuilding pool is normal preparation. Keep the same
          // launch intent and embedded loader until a prepared draw is ready.
          launchTimer = setTimeout(() => this.generate(intent), 2000);
          return;
        }
        this.ready = true;
        this.usePlaylist(data);
        this.forgetLaunch(requestId);
        await this.select(0);
      } catch (error) {
        console.debug('[TV] start not confirmed', error);
        if (intent === playbackSerial && !this.destroyed) {
          this.starting = false;
          this.launchPending = true;
          this.error = 'This TV session is still unconfirmed.';
        }
      }
    },
    forgetLaunch(id = launchId) {
      try { if (localStorage.getItem('tc-tv-launch') === id) localStorage.removeItem('tc-tv-launch'); } catch (_) {}
      if (launchId === id) { launchId = null; this.launchPending = false; }
    },
    async openPlaylist(id) {
      this.cancelReadiness(); clearTimeout(launchTimer);
      const intent = ++playbackSerial;
      this.starting = false; this.loading = true; this.connecting = true;
      try {
        const response = await fetch('/home/tv/playlist/' + encodeURIComponent(id), {signal: AbortSignal.timeout(20000)});
        if (!response.ok) {
          console.debug('[TV] playlist response unavailable', response.status, await response.text());
          throw new Error('TV playlist unavailable');
        }
        const data = await response.json();
        if (intent !== playbackSerial || this.destroyed) return;
        this.usePlaylist(data); await this.select(0);
      } catch (error) {
        console.debug('[TV] playlist unavailable', error);
        if (intent !== playbackSerial || this.destroyed) return;
        this.connecting = false;
        this.error = 'Couldn’t open this video playlist. Choose another playlist or try again.';
      } finally { if (intent === playbackSerial) this.loading = false; }
    },
    usePlaylist(data) {
      if (!data.items?.length) throw new Error('This video playlist has no available videos. Try another playlist.');
      this.stopPlayer();
      this.items = data.items.map(item => ({...item, queue_id: ++entry,
        playlist_id: data.playlist_id, playlist_title: data.title}));
      this.playlistId = data.playlist_id; this.streamPlaylistId = data.playlist_id; this.stream = data.stream || '';
      this.playlistTitle = data.title; this.selected = -1; this.failed = []; this.finished = false;
      this.failedVideos = []; this.refillError = ''; this.refillAttempts = 0; this.waiting = false;
      this.revealedCount = 0; this.sessionStarted = false;
      this.connecting = true;
    },
    acquire(start) {
      return window.playbackController.switchSource(async isCurrent => {
        const response = await fetch('/home/tv/takeover', {method: 'POST', signal: AbortSignal.timeout(20000)});
        if (!response.ok || !(await response.json()).ok) throw new Error('TV handoff not confirmed');
        if (isCurrent()) start();
      }, {keepTV: true});
    },
    cancelVisualCheck() {
      ++visualSerial; clearTimeout(visualTimer); visualRequest?.abort();
      visualRequest = null; visualTarget = null;
    },
    async inspectAhead(retries = 0) {
      if (this.destroyed || !ownsPlayback || !this.playing) return;
      const index = this.selected + 2, item = this.items[index];
      // Current and next are already visible. Never inspect a visited/revealed
      // entry after the user goes backwards through the filmstrip.
      if (!item || index < this.revealedCount || visualChecked.has(item.video_id)
          || visualTarget === item.queue_id) return;
      this.cancelVisualCheck();
      const attempt = visualSerial, intent = playbackSerial;
      visualTarget = item.queue_id;
      visualRequest = new AbortController();
      const request = visualRequest;
      const timeout = setTimeout(() => request.abort(), 20000);
      const current = () => attempt === visualSerial && intent === playbackSerial
        && !this.destroyed && ownsPlayback && this.playing && this.items[this.selected + 2] === item
        && this.selected + 2 >= this.revealedCount;
      try {
        const response = await fetch('/home/tv/playlist/' + (item.playlist_id || this.playlistId) + '/visual-check',
          {method: 'POST', signal: request.signal, body: new URLSearchParams({video_id: item.video_id})});
        const data = await response.json();
        if (!current()) return;
        if (response.status === 202) {
          if (retries < 3) visualTimer = setTimeout(() => this.inspectAhead(retries + 1), 2000);
          return;
        }
        if (!response.ok || data.video_id !== item.video_id || !['static', 'moving', 'unknown'].includes(data.verdict)) return;
        visualChecked.add(item.video_id);
        if (visualChecked.size > 240) visualChecked.delete(visualChecked.values().next().value);
        if (data.verdict === 'static') {
          this.failedVideos = [...new Set([...this.failedVideos, item.video_id])].slice(-60);
          const removed = this.selected + 2;
          this.items.splice(removed, 1);
          this.failed = this.failed.filter(index => index !== removed).map(index => index > removed ? index - 1 : index);
          // The rejected entry never had a thumbnail. Its replacement occupies
          // the same hidden slot and is checked before the next advance.
          visualTimer = setTimeout(() => this.inspectAhead(), 0);
          this.refill();
        }
      } catch (_) {
        // An unavailable preview is inconclusive and must not skip a video.
      } finally {
        clearTimeout(timeout);
        if (attempt === visualSerial) { visualRequest = null; visualTarget = null; }
      }
    },
    stopPlayer() {
      if (player) this.report('bye');
      this.cancelVisualCheck();
      this.cancelReadiness(); clearTimeout(launchTimer); clearTimeout(artTimer);
      ++refillSerial; clearTimeout(refillTimer); refillRequest = null; this.refilling = false; this.waiting = false;
      ++playbackSerial;
      ++selectionSerial;
      ++playerSerial; player?.destroy(); player = null; this.playing = false; this.playerMounted = false; this.connecting = false;
      loadedVideoId = null; releasePending = false; lastPlayerState = null;
      startedSelection = null;
      playbackRetries = 0; retryPending = null; startupRejected = false;
      this.starting = false; this.loading = false;
      reportedPlay = false; lastPos = null; lastPosAt = 0;
      ownsPlayback = false; clearInterval(progressTimer); progressTimer = null;
      this.$refs.player.replaceChildren(); this.publish();
    },
    async resume(retry = null) {
      if (!retry) { playbackRetries = 0; retryPending = null; }
      const attempt = playerSerial;
      const selection = selectionSerial;
      const intent = playbackSerial;
      try {
        await this.acquire(() => {
          if (intent !== playbackSerial || attempt !== playerSerial || selection !== selectionSerial || this.destroyed) return;
          // The iframe may have recovered while audio takeover was pending.
          if (retry && (retryPending !== retry || retry.advanced())) return;
          ownsPlayback = true; acquiredAt = clock(); releasePending = false; this.error = ''; this.playerError = '';
          // A rejected initial embed needs a reload, not a Play on the failed video.
          // Spend the single retry here, after audio takeover has succeeded.
          const reload = retry || startupRejected;
          startupRejected = false;
          if (reload) {
            playbackRetries++;
            this.playing = false; startedSelection = null;
            this.cancelVisualCheck();
          }
          if (player && (reload || loadedVideoId !== this.current?.video_id)) {
            loadedVideoId = this.current.video_id;
            player.loadVideoById(loadedVideoId, retry?.position ?? 0);
          } else player?.playVideo();
          this.publish();
        });
      } catch (error) {
        console.debug('[TV] playback handoff not confirmed', error);
        if (intent === playbackSerial && attempt === playerSerial && selection === selectionSerial && !this.destroyed
            && (!retry || (retryPending === retry && !retry.advanced()))) {
          if (retry) { this.playing = false; loadedVideoId = null; this.publish(); }
          this.connecting = false; this.playerError = 'Couldn’t start this video. Press play to try again.';
        }
      }
    },
    async select(index) {
      if (this.destroyed || !this.items[index]) return;
      if (index === this.selected && player && loadedVideoId === this.current.video_id) {
        if (this.playing) player.pauseVideo();
        else await this.resume();
        return;
      }
      if (player && this.current && index !== this.selected) this.report('track_exit');
      this.cancelVisualCheck();
      const selection = ++selectionSerial;
      startedSelection = null;
      playbackRetries = 0; retryPending = null; startupRejected = false;
      const intent = playbackSerial;
      if (index !== this.selected) reportedPlay = false;
      this.selected = index; this.finished = false; this.error = ''; this.playerError = '';
      lastPos = null; lastPosAt = 0;
      this.playlistId = this.current.playlist_id || this.playlistId;
      this.playlistTitle = this.current.playlist_title || this.playlistTitle;
      this.waiting = false;
      if (this.current.artist_art_pending) this.refreshArtwork();
      this.revealedCount = Math.min(this.items.length, Math.max(this.revealedCount, index + 2));
      this.revealCurrent();
      if (player?.loadVideoById) {
        try {
          const attempt = playerSerial;
          await this.acquire(() => {
            if (intent !== playbackSerial || attempt !== playerSerial || selection !== selectionSerial || this.destroyed) return;
            ownsPlayback = true; acquiredAt = clock(); releasePending = false;
            loadedVideoId = this.current.video_id; player.loadVideoById(loadedVideoId);
          });
        } catch (error) {
          console.debug('[TV] video selection not confirmed', error);
          if (intent === playbackSerial && selection === selectionSerial && !this.destroyed)
            this.playerError = 'Couldn’t start this video. Press play to try again.';
        }
        return;
      }
      const attempt = ++playerSerial;
      this.connecting = true;
      try {
        const api = await loadTvApi();
        if (intent !== playbackSerial || attempt !== playerSerial || selection !== selectionSerial || this.destroyed) return;
        const mount = document.createElement('div'); this.$refs.player.replaceChildren(mount);
        this.playerMounted = true;
        loadedVideoId = this.current.video_id;
        player = new api.Player(mount, {width: '100%', height: '100%', videoId: loadedVideoId,
          playerVars: {playsinline: 1, origin: location.origin, autoplay: 0, rel: 0},
          events: {
            onReady: event => {
              if (attempt !== playerSerial || this.destroyed) return;
              const frame = event.target.getIframe?.();
              if (frame) { frame.referrerPolicy = 'strict-origin-when-cross-origin'; frame.allow = 'autoplay; encrypted-media; fullscreen; picture-in-picture'; }
              if (intent === playbackSerial) this.resume();
              this.revealCurrent();
              progressTimer = setInterval(() => {
                if (!ownsPlayback || !this.playing) {
                  lastPos = null;
                  return;
                }
                this.reportPlay();
                if (Date.now() - lastTick >= 15000) { lastTick = Date.now(); this.report('tick'); }
                if (document.hidden) { lastPos = null; return; }
                const curPos = player?.getCurrentTime?.();
                const now = clock();
                if (Number.isFinite(curPos)) {
                  if (lastPos !== null) {
                    const expected = lastPos + Math.max(0, now - lastPosAt) / 1000;
                    if (Math.abs(curPos - expected) > 2.5) {
                      window.dispatchEvent(new Event('tv-playback-progress'));
                    }
                  }
                  lastPos = curPos;
                  lastPosAt = now;
                }
              }, 1000);
            },
            onStateChange: event => {
              if (attempt !== playerSerial || this.destroyed) return;
              // Startup and load transitions can report ENDED before PLAYING.
              // Only consume a completion for the selection that actually ran.
              if (event.data === 0) {
                if (!ownsPlayback || startedSelection !== selectionSerial) return;
                startedSelection = null;
              }
              if (event.data === 0 || event.data === 2) retryPending = null;
              lastPlayerState = event.data;
              // Native iframe Play also has to acquire the audio player. Pause
              // an old PLAYING notification while our release is awaiting its
              // PAUSED acknowledgement; it is not a new user Play request.
              if (event.data === 1 && !ownsPlayback) {
                const releasing = releasePending;
                this.playing = false; event.target.pauseVideo();
                if (!releasing && this.visible) this.resume();
                return;
              }
              if (event.data === 2) releasePending = false;
              // Buffering preserves the current play intent; it is not Pause.
              // The snapshot separately freezes the clock until frames resume.
              this.playing = event.data === 1 || (event.data === 3 && this.playing);
              if (this.playing) startedSelection = selectionSerial;
              if (this.playing) this.sessionStarted = true;
              if (event.data === 1 || event.data === 2) this.connecting = false;
              if (this.playing) this.reportPlay();
              if (this.playing) { this.refill(); this.inspectAhead(); }
              else this.cancelVisualCheck();
              if (event.data === 1 || event.data === 2) this.report('state', this.playing ? 'playing' : 'paused');
              this.publish();
              if (event.data === 0 && ownsPlayback) { this.report('ended'); this.next(); }
            },
            onAutoplayBlocked: () => {
              if (attempt === playerSerial && !this.destroyed) {
                this.connecting = false;
                this.playerError = 'Press play in the video to start watching.';
              }
            },
            onError: async event => {
              if (attempt !== playerSerial || this.destroyed) return;
              this.report('player_error', String(event.data));
              if (event.data === 153) {
                this.playerError = 'YouTube could not verify this player. Reload TuneConsole and try again.';
                this.stopPlayer(); return;
              }
              if (retryPending || loadedVideoId !== this.current?.video_id) return;
              if (!ownsPlayback) {
                if (this.connecting && intent === playbackSerial && selection === selectionSerial)
                  startupRejected = true;
                return;
              }
              const started = startedSelection === selectionSerial;
              if (started && lastPlayerState === 2) return;
              const position = player.getCurrentTime?.();
              const retry = retryPending = {
                position: started && Number.isFinite(position) && position > 0 ? position : lastPos ?? 0,
                advanced: () => started && player.getCurrentTime?.() > position,
              };
              // A late iframe error can arrive while frames are still playing.
              // Check the clock before interrupting playback or consuming the retry.
              if (started && this.playing && Number.isFinite(position)) {
                await new Promise(resolve => setTimeout(resolve, 500));
                if (retryPending !== retry) return;
                if (retry.advanced()) { retryPending = null; return; }
              }
              if (playbackRetries === 0) {
                try { await this.resume(retry); }
                finally { if (retryPending === retry) retryPending = null; }
                return;
              }
              retryPending = null;
              this.playing = false; startedSelection = null;
              this.cancelVisualCheck(); this.publish();
              loadedVideoId = null;
              if (![2, 100, 101, 150].includes(event.data)) {
                this.connecting = false;
                this.playerError = 'This video could not play. Press play to retry.';
                return;
              }
              this.failed = [...this.failed, this.selected];
              this.failedVideos = [...new Set([...this.failedVideos, this.current.video_id])].slice(-60);
              this.next(true);
            },
          }});
      } catch (_) {
        if (intent === playbackSerial && attempt === playerSerial && !this.destroyed) {
          this.stopPlayer(); this.playerError = 'The video player could not load. Press Play TV to try again.';
        }
      }
    },
    next(unavailable = false) {
      const next = this.items.findIndex((_, index) => index > this.selected && !this.failed.includes(index));
      if (next >= 0) this.select(next);
      else {
        this.playing = false; this.waiting = true; this.connecting = true;
        if (unavailable) this.refillAttempts = Math.max(this.refillAttempts, 10);
        if (this.refillError) this.continuationFailed(this.refillError);
        else this.refill();
        this.publish();
      }
    },
    continuationFailed(message) {
      this.refillError = message;
      if (this.waiting) { this.connecting = false; this.playerError = message; }
    },
    async refill() {
      if (this.refilling || this.refillError || this.destroyed || !ownsPlayback
          || this.items.length - this.selected - 1 > 2) return;
      clearTimeout(refillTimer);
      this.refilling = true;
      const intent = playbackSerial, attempt = ++refillSerial;
      refillRequest ||= window.crypto?.randomUUID?.() || String(Date.now()) + '-' + Math.random().toString(36).slice(2);
      const exclude = [...new Set([...this.failedVideos, ...this.items.slice(this.selected + 1).map(item => item.video_id)])].slice(-60);
      const body = new URLSearchParams({stream: this.stream, request_id: refillRequest,
        current: this.current.video_id, exclude: JSON.stringify(exclude),
        recent: JSON.stringify(this.items.slice(0, this.selected + 1).map(item => item.video_id).slice(-60))});
      try {
        const response = await fetch('/home/tv/playlist/' + this.streamPlaylistId + '/refill',
          {method: 'POST', body, signal: AbortSignal.timeout(20000)});
        if (!response.ok) {
          console.debug('[TV] continuation response unavailable', response.status, await response.text());
          throw new Error('TV continuation failed');
        }
        const data = await response.json();
        if (intent !== playbackSerial || attempt !== refillSerial || this.destroyed || !ownsPlayback) return;
        if (response.status === 202 || response.ok && !data.items?.length) {
          if (++this.refillAttempts >= 12) this.continuationFailed('We couldn’t find the next video. Reset TV or choose a longer video length.');
          else refillTimer = setTimeout(() => this.refill(), 2000);
          return;
        }
        this.stream = data.stream; this.streamPlaylistId = data.playlist_id;
        const upcoming = new Set(this.items.slice(this.selected + 1).map(item => item.video_id));
        const additions = data.items.filter(item => !upcoming.has(item.video_id) && !this.failedVideos.includes(item.video_id));
        this.items.push(...additions.map(item => ({...item, queue_id: ++entry,
          playlist_id: data.playlist_id, playlist_title: data.title})));
        refillRequest = null; this.refillAttempts = 0;
        // Retain at most 24 visited videos and the small prepared lookahead.
        const trim = Math.max(0, this.selected - 23);
        if (trim) {
          this.items.splice(0, trim); this.selected -= trim;
          this.revealedCount = Math.max(0, this.revealedCount - trim);
          this.failed = this.failed.filter(index => index >= trim).map(index => index - trim);
        }
        if (this.waiting && additions.length) this.next();
        else if (!additions.length) refillTimer = setTimeout(() => this.refill(), 2000);
        this.inspectAhead();
      } catch (error) {
        console.debug('[TV] next videos unavailable', error);
        if (intent === playbackSerial && attempt === refillSerial && !this.destroyed) {
          if (++this.refillAttempts >= 3) this.continuationFailed('The next videos could not load. Reset TV to continue.');
          else refillTimer = setTimeout(() => this.refill(), 3000);
        }
      } finally {
        if (attempt === refillSerial) this.refilling = false;
      }
    },
    applyStatus(data) {
      this.ready = data.ready;
      this.preparing = !data.ready;
      this.maxMinutes = data.max_minutes;
      this.seedThumbs = Array.isArray(data.thumbnails) ? data.thumbnails : [];
      this.selectedGenres = Array.isArray(data.genres) ? data.genres : [];
    },
    selectParamsTab(name, focus = false) {
      this.paramsTab = name;
      try { sessionStorage.setItem('tv_tuning_tab', name); } catch (_) {}
      if (focus) this.$nextTick(() => this.$refs[name + 'Tab']?.focus());
    },
    moveParamsTab(direction) {
      const tabs = ['genres', 'length'];
      const current = tabs.includes(this.paramsTab) ? this.paramsTab : tabs[0];
      this.selectParamsTab(tabs[(tabs.indexOf(current) + direction + tabs.length) % tabs.length], true);
    },
    async loadControls() {
      controlsRequest?.abort();
      const request = controlsRequest = new AbortController();
      try {
        const response = await fetch('/home/tv/controls', {signal: AbortSignal.any([request.signal, AbortSignal.timeout(8000)])});
        if (!response.ok) return;
        const data = await response.json();
        if (request !== controlsRequest || this.destroyed) return;
        const lengthPristine = !this.lengthDraftChanged;
        const genresPristine = !this.genresDirty;
        this.maxMinutes = data.max_minutes;
        this.selectedGenres = Array.isArray(data.genres) ? data.genres : [];
        this.genreOptions = Array.isArray(data.genre_options) ? data.genre_options : [];
        if (lengthPristine) this.draft = lengthDraftFor(this.maxMinutes);
        if (genresPristine) this.draftGenres = [...this.selectedGenres];
      } catch (_) {}
      finally { if (request === controlsRequest) controlsRequest = null; }
    },
    openParams() {
      if (this.savingParams) return;
      this.paramsError = '';
      this.draft = lengthDraftFor(this.maxMinutes);
      this.draftGenres = [...this.selectedGenres];
      this.genreQuery = '';
      this.$refs.params.showModal();
      this.loadControls();
    },
    async postParams(payload, {closeOnSuccess = true} = {}) {
      if (this.savingParams) return;
      this.savingParams = true; this.paramsError = '';
      try {
        const response = await fetch('/home/tv', {method: 'POST', signal: AbortSignal.timeout(20000),
          body: new URLSearchParams(payload)});
        if (!response.ok) {
          console.debug('[TV] parameters response unavailable', response.status, await response.text());
          throw new Error('TV parameters failed');
        }
        const data = await response.json();
        if (this.destroyed) return;
        this.cancelReadiness();
        this.applyStatus(data);
        this.draft = lengthDraftFor(this.maxMinutes);
        this.draftGenres = [...this.selectedGenres];
        if (closeOnSuccess) this.$refs.params.close();
        this.error = data.message || '';
        if (!this.ready && !this.playerMounted && !this.starting) this.readiness();
      } catch (error) {
        console.debug('[TV] parameter changes not confirmed', error);
        if (!this.destroyed) {
          this.paramsError = 'Changes not confirmed. Your choice is kept here.';
        }
      } finally { this.savingParams = false; }
    },
    applyLength() {
      return this.postParams({max_minutes: this.lengths[this.draft] ?? 'unlimited'});
    },
    applyGenres() {
      return this.postParams({genres: JSON.stringify(this.draftGenres)});
    },
    resetTuning() {
      this.genreQuery = '';
      return this.postParams({reset_tuning: '1'}, {closeOnSuccess: false});
    },
    externalPlayback() {
      // Revoke pending work without changing the mounted player's lifetime:
      // its callbacks must still work when the user explicitly resumes TV.
      ++playbackSerial;
      this.cancelVisualCheck();
      this.cancelReadiness(); clearTimeout(launchTimer); clearTimeout(artTimer);
      ++refillSerial; clearTimeout(refillTimer); this.refilling = false; this.waiting = false;
      this.starting = false; this.connecting = false; this.loading = false;
      ownsPlayback = false;
      startedSelection = null;
      playbackRetries = 0; lastPos = null; lastPosAt = 0;
      retryPending = null; startupRejected = false;
      releasePending = !!player && (player.getPlayerState?.() ?? lastPlayerState) !== 2;
      player?.pauseVideo(); this.playing = false; this.publish();
    },
    async another() {
      if (this.resetting) return;
      this.resetting = true;
      const intent = playbackSerial;
      try {
        const response = await fetch('/home/tv/reset', {method: 'POST', signal: AbortSignal.timeout(20000)});
        if (!response.ok) {
          console.debug('[TV] reset response unavailable', response.status, await response.text());
          throw new Error('TV reset failed');
        }
        const data = await response.json();
        if (!data.ok) throw new Error('TV reset not confirmed');
        if (intent !== playbackSerial || this.destroyed) return;
        this.stopPlayer(); this.items = []; this.finished = false;
        this.forgetLaunch();
        await this.start();
      } catch (error) {
        console.debug('[TV] reset not confirmed', error);
        if (intent === playbackSerial && !this.destroyed)
          this.error = 'Reset not confirmed. Keep watching or try again.';
      } finally { this.resetting = false; }
    },
    destroy() {
      controlsRequest?.abort();
      this.destroyed = true; this.stopPlayer();
      viewObserver?.disconnect();
      window.removeEventListener('app-page-changed', updateView);
      window.removeEventListener('hashchange', updateView);
      window.removeEventListener('home-area-loaded', updateView);
      window.removeEventListener('resize', layoutView);
      window.removeEventListener('animationend', layoutView);
      if (visibilityHandler) document.removeEventListener('visibilitychange', visibilityHandler);
      if (window.tvPlaybackControls === this.controls) delete window.tvPlaybackControls;
    },
  };
}
