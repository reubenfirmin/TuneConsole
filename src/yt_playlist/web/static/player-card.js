function mountNowPlayingDock() {
  const card = document.querySelector('.global-now-playing');
  const slot = document.querySelector('.sidebar-dock-slot');
  const origin = document.querySelector('.global-now-playing-slot');
  if (!card || !slot || !origin) return;
  const standalone = document.body.classList.contains('app-standalone');
  const target = !standalone && window.matchMedia('(min-width: 65rem)').matches ? slot : origin;
  if (card.parentElement !== target) target.appendChild(card);
  const measure = () => {
    document.body.style.setProperty('--app-topbar-height',
      (document.querySelector('.topbar')?.getBoundingClientRect().height || 0) + 'px');
    const floating = document.body.classList.contains('app-standalone') ||
      window.matchMedia('(max-width: 64.999rem)').matches;
    const height = floating && card.getClientRects().length
      ? Math.max(0, window.innerHeight - origin.getBoundingClientRect().top) : 0;
    document.body.style.setProperty('--playback-dock-height', height + 'px');
  };
  measure();
  if (!window.__homeDockBound) {
    window.__homeDockBound = true;
    window.addEventListener('resize', mountNowPlayingDock);
    window.addEventListener('app-page-changed', mountNowPlayingDock);
    const observer = new ResizeObserver(measure);
    observer.observe(card);
    const topbar = document.querySelector('.topbar');
    if (topbar) observer.observe(topbar);
  }
}

function playerStatus() {
  return {
    connected: false,
    nowPlaying: null,
    statusPending: false,
    resumeMode: null,
    timing: {position: null, duration: null},
    metadataOverrides: {},
    pendingRating: null,
    ratingSequence: 0,
    ratingTail: null,
    ratingRead: null,
    confirmedRatings: {},
    skipping: false,
    toggling: false,
    albumArtworkAvailable: false,
    currentLocation: location.href,
    mixedEntry: null,
    playbackStarting: false,
    playbackRestored: false,
    pauseRequested: false,
    controlPaused() {
      return this.playbackStarting || this.playbackRestored ? this.pauseRequested : this.nowPlaying?.paused;
    },
    sourceLinkVisible() {
      const source = this.nowPlaying && this.nowPlaying.source;
      if (!source || source.external || !source.url) return false;
      const target = new URL(source.url, location.href);
      const current = new URL(this.currentLocation);
      if (target.origin !== current.origin) return false;
      if (target.pathname.replace(/\/+$/, '') !== current.pathname.replace(/\/+$/, '')) return true;
      if (source.kind === 'radio') return current.hash !== '#radio';
      if (source.kind === 'tv') return current.hash !== '#tv';
      return source.kind === 'album' &&
        target.searchParams.get('browse') !== current.searchParams.get('browse');
    },
    sourceName() {
      const kind = this.nowPlaying?.source?.kind || '';
      return kind === 'radio' ? 'radio' : kind === 'tv' ? 'TV' : kind;
    },
    init() {
      window.playbackStatus.start();
      const current = window.playbackController.state();
      if (current) this.applyQueue(current);
      else if (window.playbackStatus.snapshot) this.apply(window.playbackStatus.snapshot);
    },
    publishLike() {
      if (!this.nowPlaying || !(this.nowPlaying.video_id || this.nowPlaying.recording_id)) return;
      window.dispatchEvent(new CustomEvent('track-like-changed', { detail: {
        videoId: this.nowPlaying.video_id,
        recordingId: this.nowPlaying.recording_id,
        liked: this.nowPlaying.likeStatus === 'LIKE',
        likeStatus: this.nowPlaying.likeStatus,
      }}));
    },
    refreshLike() {
      if (this.statusPending || !this.nowPlaying) return;
      const recordingId = this.mixedEntry?.recordingId;
      const key = recordingId ? 'recording:' + recordingId : this.nowPlaying.video_id;
      // Either the incoming HTML or the persistent player can predate a saved
      // rating. Read it again after navigation rather than broadcasting a cache
      // over fresh HTML or losing a confirmed click made while that HTML loaded.
      // A local pending choice stays visible until its existing write settles.
      if (this.pendingRating?.key === key) this.publishLike();
      else if (recordingId) this.loadQueueRating(recordingId, key);
      else window.playbackStatus.refresh();
    },
    updateMetadata(detail) {
      const key = detail.recordingId ? 'recording:' + detail.recordingId : detail.videoId;
      if (!key) return;
      const metadata = this.metadataOverrides[key] = { title: detail.title, artist: detail.artist };
      if (this.nowPlaying && (detail.recordingId && this.nowPlaying.recording_id === detail.recordingId ||
          detail.videoId && this.nowPlaying.video_id === detail.videoId)) Object.assign(this.nowPlaying, metadata);
    },
    applyProgress(progress) {
      if (this.mixedEntry && !this.mixedEntry.videoId) return;
      this.timing = progress && progress.videoId === this.nowPlaying?.video_id ? progress :
        {position: null, duration: null};
    },
    timeLabel(seconds) {
      if (seconds === null || !Number.isFinite(seconds)) return '--:--';
      const total = Math.floor(seconds), minutes = Math.floor(total / 60);
      const tail = String(total % 60).padStart(2, '0');
      return minutes >= 60 ? Math.floor(minutes / 60) + ':' + String(minutes % 60).padStart(2, '0') + ':' + tail :
        minutes + ':' + tail;
    },
    setFavicon(playing) {
      const icon = document.querySelector('link[rel="icon"][data-playing-href]');
      if (!icon) return;
      icon.dataset.idleHref ||= icon.getAttribute('href');
      const href = playing ? icon.dataset.playingHref : icon.dataset.idleHref;
      if (icon.getAttribute('href') !== href) icon.setAttribute('href', href);
    },
    apply(d) {
      if (this.mixedEntry) return;
      this.connected = !!d.connected;
      const live = this.connected && d.now_playing;
      const lastKnown = this.connected && d.last_known_player;
      const paused = this.connected && d.resumable_player?.ended !== true && d.resumable_player;
      const player = live || lastKnown || paused || d.radio_resume;
      this.statusPending = !live && !!lastKnown;
      this.resumeMode = live || lastKnown ? null : paused ? 'player' : player ? 'radio' : null;
      const next = player ? { ...player } : null;
      if (next) next.likeStatus = window.tcRatings.pending({recordingId: next.recording_id,
        videoId: next.video_id}) || next.likeStatus;
      if (next?.resume_unverified) next.paused = true;
      if (next) Object.assign(next, this.metadataOverrides['recording:' + next.recording_id] ||
        this.metadataOverrides[next.video_id]);
      if (next && !this.statusPending && !this.pendingRating) this.confirmedRatings[next.video_id] = next.likeStatus;
      const pending = this.pendingRating;
      if (pending) {
        if (!this.connected || !next || next.video_id !== pending.videoId ||
            (!this.statusPending && pending.settled &&
             (next.likeStatus === pending.likeStatus || Date.now() >= pending.expires))) {
          this.pendingRating = null;
        } else {
          // A status request can finish before the rating API write. Keep both hearts on the
          // requested state until the backend confirms it, with a bounded wait.
          next.likeStatus = pending.likeStatus;
        }
      }
      this.nowPlaying = next;
      this.applyProgress(window.playbackStatus.progress());
      this.setFavicon(live?.paused === false && !!live.video_id);
      if (!this.statusPending) this.publishLike();
    },
    applyQueue({entry, paused, failed, starting, restored, pauseRequested, position}) {
      // YouTube reports its own actual song. Queue metadata is only the
      // playback source for local audio; it must never replace that report.
      if (entry?.source === 'youtube') entry = null;
      const changedTrack = this.mixedEntry?.recordingId !== entry?.recordingId ||
        this.mixedEntry?.mediaUrl !== entry?.mediaUrl || this.mixedEntry?.videoId !== entry?.videoId;
      this.mixedEntry = entry ?? null;
      this.playbackStarting = !!starting;
      this.playbackRestored = !!restored;
      this.pauseRequested = !!pauseRequested;
      if (!entry) {
        this.apply(window.playbackStatus.snapshot || {connected: false});
        return;
      }
      this.setFavicon(paused === false && !failed && !starting && !restored && !pauseRequested);
      this.connected = true;
      this.statusPending = false;
      this.resumeMode = null;
      const duration = Number.isFinite(entry.duration) && entry.duration > 0 ? entry.duration : null;
      if (changedTrack || this.timing.duration === null && duration !== null) {
        const initialPosition = duration === null ? null : Number.isFinite(position) ? position : 0;
        this.timing = {position: initialPosition, duration};
      } else if (paused && Number.isFinite(position) && this.timing.position !== position) {
        this.timing = {...this.timing, position};
      }
      const ratingKey = entry.recordingId ? 'recording:' + entry.recordingId : entry.videoId;
      const pendingRating = this.pendingRating;
      this.nowPlaying = {title: entry.title, artist: entry.artist, thumbnail: entry.thumbnail,
        recording_id: entry.recordingId, video_id: entry.videoId, paused: paused ?? !!failed,
        source: entry.radio ? {kind: 'radio', title: 'On Air', url: '/#radio'} : entry.playbackContext || null,
        likeStatus: pendingRating && pendingRating.key === ratingKey ? pendingRating.likeStatus :
          (ratingKey && this.confirmedRatings[ratingKey]) || 'INDIFFERENT'};
      if (entry.videoId) this.applyProgress(window.playbackStatus.progress());
      if (changedTrack && entry.recordingId) this.loadQueueRating(entry.recordingId, ratingKey);
    },
    async loadQueueRating(recordingId, key) {
      const sequence = this.ratingSequence;
      this.ratingRead?.abort();
      const request = this.ratingRead = new AbortController();
      try {
        const response = await fetch(`/track/recording/${recordingId}/rating`, {
          signal: AbortSignal.any([request.signal, AbortSignal.timeout(5000)]), cache: 'no-store',
        });
        if (!response.ok) return;
        const result = await response.json();
        if (request.signal.aborted || this.ratingRead !== request ||
            this.mixedEntry?.recordingId !== recordingId || this.pendingRating?.key === key ||
            this.ratingSequence !== sequence) return;
        this.confirmedRatings[key] = result.status;
        this.nowPlaying.likeStatus = result.status;
        this.publishLike();
      } catch (error) {
        if (!request.signal.aborted) console.debug('Track rating unavailable', error);
      } finally {
        if (this.ratingRead === request) this.ratingRead = null;
      }
    },
    ratingChanged(detail) {
      if (this.nowPlaying && (detail.recordingId && detail.recordingId === this.nowPlaying.recording_id ||
          detail.videoId && detail.videoId === this.nowPlaying.video_id)) {
        this.nowPlaying.likeStatus = detail.likeStatus;
      }
    },
    rate(action, desiredStatus = null) {
      if (!this.nowPlaying || this.statusPending || this.skipping) return;
      const want = action === 'like' ? 'LIKE' : 'DISLIKE';
      const previous = this.nowPlaying.likeStatus;
      const videoId = this.nowPlaying.video_id;
      const queued = window.playbackController?.state?.()?.entry;
      const entry = this.mixedEntry || (queued?.source === 'youtube' && queued.videoId === videoId &&
        queued.recordingId && queued.recordingId === this.nowPlaying.recording_id ? queued : null);
      const recordingId = entry?.recordingId || this.nowPlaying.recording_id;
      const key = recordingId ? 'recording:' + recordingId : videoId;
      if (!(key in this.confirmedRatings)) this.confirmedRatings[key] = previous;
      const sequence = ++this.ratingSequence;
      this.nowPlaying.likeStatus = desiredStatus || (previous === want ? 'INDIFFERENT' : want);
      const likeStatus = this.nowPlaying.likeStatus;
      const advancing = likeStatus === 'DISLIKE';
      if (advancing) this.skipping = true;
      this.pendingRating = { sequence, key, videoId, likeStatus: this.nowPlaying.likeStatus,
                             settled: false, expires: Date.now() + 10000 };
      this.publishLike();
      const task = window.tcRatings.enqueue({recordingId, videoId, likeStatus,
          advance: !entry, listeningChoice: entry?.listeningChoice || ''})
        .then(ok => {
          if (ok) {
            this.confirmedRatings[key] = likeStatus;
            if (this.mixedEntry && this.pendingRating?.sequence === sequence) this.pendingRating = null;
            if (entry && advancing &&
                (this.mixedEntry === entry || window.playbackController?.state?.()?.entry === entry) &&
                this.nowPlaying?.video_id === videoId)
              window.playbackController.command('next', entry.source === 'youtube' ? videoId : undefined);
            if (window.tvPlaybackControls?.active()) window.tvPlaybackControls.rated(videoId, likeStatus);
          }
        }).finally(() => {
          if (this.pendingRating?.sequence === sequence) {
            this.pendingRating.settled = true;
            this.pendingRating.expires = Date.now() + 10000;
          }
          if (advancing) this.skipping = false;
          window.playbackStatus.refresh();
          if (this.ratingTail === task) this.ratingTail = null;
        });
      this.ratingTail = task;
      return task;
    },
    async next() {
      const controller = window.playbackController;
      if (this.mixedEntry) return controller.command('next');
      if (!this.connected || this.statusPending || this.resumeMode || this.skipping) return;
      const videoId = this.nowPlaying?.video_id;
      const entry = controller.state()?.entry;
      if (videoId && entry?.source === 'youtube' && entry.videoId === videoId)
        return controller.command('next', videoId);
      this.skipping = true;
      try {
        await controller.command('next', videoId);
      } finally {
        this.skipping = false;
      }
    },
    async toggle() {
      const controller = window.playbackController;
      if (!this.connected || this.statusPending || !this.nowPlaying || this.toggling) return;
      this.toggling = true;
      try {
        // Keep the action the listener clicked even if a heartbeat updates the
        // controller while it acquires ownership of playback.
        return await controller.command(this.controlPaused() ? 'play' : 'pause',
          this.mixedEntry ? undefined : this.nowPlaying.video_id);
      } finally {
        this.toggling = false;
      }
    },
  };
}
window.mountNowPlayingDock = mountNowPlayingDock;
