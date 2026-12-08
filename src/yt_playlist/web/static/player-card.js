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

function samePlaybackEntry(a, b) {
  if (!a || !b) return false;
  if (a === b) return true;
  if (a.source !== b.source) return false;
  if (a.occurrenceId && b.occurrenceId)
    return a.occurrenceId === b.occurrenceId && a.playlistId === b.playlistId;
  if (a.mixLaunchId && b.mixLaunchId)
    return a.mixLaunchId === b.mixLaunchId &&
      (a.recordingId && b.recordingId ? a.recordingId === b.recordingId
        : a.videoId === b.videoId && a.mediaUrl === b.mediaUrl);
  if (a.radioLaunchId && b.radioLaunchId)
    return a.radioLaunchId === b.radioLaunchId && a.recordingId === b.recordingId;
  if (a.albumId && b.albumId)
    return a.albumId === b.albumId && a.recordingId === b.recordingId;
  return Boolean(a.recordingId && b.recordingId
    ? a.recordingId === b.recordingId && a.videoId === b.videoId && a.mediaUrl === b.mediaUrl
    : a.videoId && a.videoId === b.videoId);
}

function playerStatus() {
  return {
    connected: false,
    nowPlaying: null,
    statusPending: false,
    resumeMode: null,
    timing: {position: null, duration: null},
    metadataOverrides: {},
    ratingTail: null,
    ratingRead: null,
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
      // Either the incoming HTML or the persistent player can predate a saved
      // rating. Read it again after navigation rather than broadcasting a cache
      // over fresh HTML or losing a confirmed click made while that HTML loaded.
      // A local pending choice stays visible until its existing write settles.
      if (window.tcRatings.pending({recordingId: this.nowPlaying.recording_id,
          videoId: this.nowPlaying.video_id})) this.publishLike();
      else if (recordingId) this.loadQueueRating(recordingId);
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
      const player = live || lastKnown || paused;
      this.statusPending = !live && !!lastKnown;
      this.resumeMode = live || lastKnown ? null : paused ? 'player' : null;
      const next = player ? { ...player } : null;
      if (next) {
        const subject = {recordingId: next.recording_id, videoId: next.video_id};
        if (!this.statusPending) window.tcRatings.observe(subject, next.likeStatus, d.ratingVersion ?? 0);
        next.likeStatus = window.tcRatings.current(subject) || next.likeStatus;
      }
      if (next?.resume_unverified) next.paused = true;
      if (next) Object.assign(next, this.metadataOverrides['recording:' + next.recording_id] ||
        this.metadataOverrides[next.video_id]);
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
      this.nowPlaying = {title: entry.title, artist: entry.artist, thumbnail: entry.thumbnail,
        recording_id: entry.recordingId, video_id: entry.videoId, paused: paused ?? !!failed,
        source: entry.radio ? {kind: 'radio', title: 'On Air', url: '/#radio'} : entry.playbackContext || null,
        likeStatus: window.tcRatings.current(entry) || 'INDIFFERENT'};
      if (entry.videoId) this.applyProgress(window.playbackStatus.progress());
      if (changedTrack && entry.recordingId) this.loadQueueRating(entry.recordingId);
    },
    async loadQueueRating(recordingId) {
      const version = window.tcRatings.version();
      this.ratingRead?.abort();
      const request = this.ratingRead = new AbortController();
      try {
        const response = await fetch(`/track/recording/${recordingId}/rating`, {
          signal: AbortSignal.any([request.signal, AbortSignal.timeout(5000)]), cache: 'no-store',
        });
        if (!response.ok) return;
        const result = await response.json();
        if (request.signal.aborted || this.ratingRead !== request ||
            this.mixedEntry?.recordingId !== recordingId) return;
        const subject = {recordingId, videoId: this.nowPlaying.video_id};
        window.tcRatings.observe(subject, result.status, version);
        this.nowPlaying.likeStatus = window.tcRatings.current(subject) || this.nowPlaying.likeStatus;
      } catch (error) {
        if (!request.signal.aborted) console.debug('Track rating unavailable', error);
      } finally {
        if (this.ratingRead === request) this.ratingRead = null;
      }
    },
    ratingChanged(detail) {
      if (this.nowPlaying && (detail.recordingId && this.nowPlaying.recording_id
          ? detail.recordingId === this.nowPlaying.recording_id
          : detail.videoId && detail.videoId === this.nowPlaying.video_id)) {
        this.nowPlaying.likeStatus = detail.likeStatus;
      }
    },
    rate(action, desiredStatus = null) {
      if (!this.nowPlaying || this.statusPending || this.skipping) return;
      const want = action === 'like' ? 'LIKE' : 'DISLIKE';
      const previous = this.nowPlaying.likeStatus;
      const videoId = this.nowPlaying.video_id;
      const queued = window.playbackController?.state?.()?.entry;
      const queuedRecording = queued?.actualRecordingId || queued?.recordingId;
      const entry = this.mixedEntry || (queued?.source === 'youtube' && queued.videoId === videoId &&
        queuedRecording && (queuedRecording === this.nowPlaying.recording_id ||
          queued.recordingId === this.nowPlaying.recording_id) ? queued : null);
      const recordingId = entry?.recordingId || this.nowPlaying.recording_id;
      this.nowPlaying.likeStatus = desiredStatus || (previous === want ? 'INDIFFERENT' : want);
      const likeStatus = this.nowPlaying.likeStatus;
      const advancing = likeStatus === 'DISLIKE';
      if (advancing) this.skipping = true;
      const task = window.tcRatings.enqueue({recordingId, videoId, likeStatus,
          advance: !entry, listeningChoice: entry?.listeningChoice || ''})
        .then(ok => {
          if (ok) {
            if (this.nowPlaying && (recordingId ? this.nowPlaying.recording_id === recordingId :
                this.nowPlaying.video_id === videoId))
              this.nowPlaying.likeStatus = window.tcRatings.current({recordingId, videoId}) || likeStatus;
            if (entry && advancing &&
                (samePlaybackEntry(this.mixedEntry, entry) ||
                  samePlaybackEntry(window.playbackController?.state?.()?.entry, entry)) &&
                this.nowPlaying?.video_id === videoId)
              window.playbackController.command('next', entry.source === 'youtube' ? videoId : undefined);
            if (window.tvPlaybackControls?.active()) window.tvPlaybackControls.rated(videoId, likeStatus);
          }
        }).finally(() => {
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
