// One status owner for the whole document. Components consume bridge-status events and can
// read the cached snapshot when they mount after the first response or an HTMX replacement.
(function () {
  if (window.playbackStatus) return;
  let timer = null, followUp = null, inFlight = null, queued = null, progressTimer = null, expiry = null, sample = null, bridgeSnapshot = null;
  const clock = () => window.performance?.now() ?? Date.now();
  const number = value => typeof value === 'number' && Number.isFinite(value);

  function progress() {
    if (!sample) return null;
    const age = sample.age + Math.max(0, clock() - sample.receivedAt) / 1000;
    // Match the server's heartbeat expiry even if the next HTTP request hangs.
    if (age >= 8) return null;
    let position = sample.position;
    if (position !== null && !sample.paused) position += age;
    if (position !== null && sample.duration !== null) position = Math.min(position, sample.duration);
    return {videoId: sample.videoId, position, duration: sample.duration};
  }

  function emitProgress() {
    window.dispatchEvent(new CustomEvent('playback-progress', {detail: progress()}));
  }

  function stopProgressTimer() {
    if (progressTimer !== null) clearInterval(progressTimer);
    progressTimer = null;
  }

  function startProgressTimer() {
    stopProgressTimer();
    if (document.hidden || !sample || sample.paused || sample.position === null || !progress()) return;
    progressTimer = setInterval(() => {
      if (document.hidden) { stopProgressTimer(); return; }
      const current = progress();
      emitProgress();
      if (!current || !sample || sample.paused || current.position === null ||
          (current.duration !== null && current.position >= current.duration)) {
        stopProgressTimer();
      }
    }, 100);
  }

  function publish(data, requestedAt = null, ratingVersion = data.ratingVersion ?? 0) {
    data = {...data, ratingVersion};
    bridgeSnapshot = data;
    window.playbackStatus.audioSnapshot = data;
    const tv = window.tvPlaybackControls;
    if (requestedAt !== null) {
      tv?.observeAudio?.(data, requestedAt);
      window.playbackController?.observeYouTube(data, requestedAt);
    }
    if (tv?.active()) data = {...data, connected: true, now_playing: tv.snapshot(),
      resumable_player: null, radio: false, radio_ready: false};
    stopProgressTimer();
    if (expiry !== null) clearTimeout(expiry);
    expiry = null;
    const playing = data.connected && data.now_playing;
    sample = playing?.video_id ? {
      videoId: playing.video_id,
      // An advancing media clock can still be silent after a failed resume.
      // Do not display that clock as listening progress.
      position: !playing.resume_unverified && number(playing.position) && playing.position >= 0 ? playing.position : null,
      duration: number(playing.duration) && playing.duration > 0 ? playing.duration : null,
      paused: playing.paused !== false || playing.advancing === false || playing.output_ready === false ||
        playing.ended === true || playing.muted || playing.tab_muted || playing.resume_unverified,
      receivedAt: clock(),
      age: number(playing.snapshot_age) ? Math.max(0, playing.snapshot_age) : 0,
    } : null;
    window.playbackStatus.snapshot = data;
    emitProgress();
    window.dispatchEvent(new CustomEvent('bridge-status', {detail: data}));
    // Paused/ended tracks do not animate. Still expire their displayed timing
    // if the next status request hangs, without adding another polling loop.
    if (sample && progress()) {
      expiry = setTimeout(() => {
        expiry = null;
        stopProgressTimer();
        emitProgress();
      }, Math.ceil((8 - sample.age) * 1000));
    }
    startProgressTimer();
  }

  function fetchStatus() {
    const request = {controller: new AbortController(), promise: null, startedAt: clock(),
      ratingVersion: window.tcRatings?.version() ?? 0};
    const deadline = setTimeout(() => request.controller.abort(), 7000);
    inFlight = request;
    request.promise = fetch('/bridge/status', {signal: request.controller.signal})
      .then(response => {
        if (!response.ok) throw new Error('Playback status unavailable');
        return response.json();
      })
      .then(data => {
        if (!data || typeof data.connected !== 'boolean') throw new Error('Invalid playback status');
        if (inFlight === request) publish(data, request.startedAt, request.ratingVersion);
      })
      .catch(() => {
        if (inFlight !== request) return;
        // Retain the song for the persistent card without publishing a live sample.
        publish({connected: !!bridgeSnapshot?.connected,
          last_known_player: bridgeSnapshot?.connected &&
            (bridgeSnapshot.now_playing || bridgeSnapshot.last_known_player),
          resumable_player: bridgeSnapshot?.resumable_player,
          ratingVersion: bridgeSnapshot?.ratingVersion});
      })
      .finally(() => {
        clearTimeout(deadline);
        if (inFlight === request) inFlight = null;
      });
    return request.promise;
  }

  function cancelFollowUp() {
    if (followUp !== null) clearTimeout(followUp);
    followUp = null;
  }

  function refresh() {
    cancelFollowUp();
    if (!inFlight) return fetchStatus();
    if (!queued) {
      const pending = inFlight.promise.then(() => {
        if (queued !== pending) return;
        queued = null;
        return fetchStatus();
      });
      queued = pending;
    }
    return queued;
  }

  function refreshSoon(delayMs = 250) {
    cancelFollowUp();
    followUp = setTimeout(() => {
      followUp = null;
      refresh();
    }, delayMs);
  }

  function pollTick() {
    if (inFlight) return;
    if (document.hidden && (!sample || sample.paused) && !window.tvPlaybackControls?.active()) return;
    fetchStatus();
  }

  function start() {
    if (timer !== null) return;
    timer = setInterval(pollTick, document.getElementById('home') ? 3000 : 2500);
    refresh();
  }

  function stop() {
    clearInterval(timer);
    timer = null;
    cancelFollowUp();
    const request = inFlight;
    inFlight = null;
    queued = null;
    request?.controller.abort();
    stopProgressTimer();
    if (expiry !== null) clearTimeout(expiry);
    expiry = null;
    sample = null;
    emitProgress();
  }

  window.playbackStatus = {snapshot: null, start, refresh, refreshSoon, stop, progress};
  window.addEventListener('tv-playback-state', () => publish(bridgeSnapshot || {connected: false}));
  window.addEventListener('pagehide', stop);
  window.addEventListener('pageshow', start);
  document.addEventListener('visibilitychange', () => {
    if (document.hidden) {
      stopProgressTimer();
    } else if (timer !== null) {
      refresh();
      startProgressTimer();
    }
  });
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', start, {once: true});
  else start();
})();
