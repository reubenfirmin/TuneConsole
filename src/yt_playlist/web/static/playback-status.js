// One status owner for the whole document. Subscribes to server push invalidations
// over /live/ws and fetches authoritative snapshots on change so components consume
// bridge-status and radio-live-update events without steady-state polling loops.
(function () {
  if (window.playbackStatus) return;
  let active = false, socket = null, reconnectTimer = null, reconnectDelay = 250, hadOpened = false;
  let radioSubscribed = false, followUp = null, inFlight = null, pendingRefresh = false, queuedPromise = null, resolveQueued = null;
  let progressTimer = null, expiry = null, sample = null, bridgeSnapshot = null;
  let lastPlaybackVersion = null, serverPlaybackVersion = null;
  let lastRadioVersion = null, serverRadioVersion = null;
  const clock = () => window.performance?.now() ?? Date.now();
  const number = value => typeof value === 'number' && Number.isFinite(value);
  const parseVersion = header => {
    if (header === null || header === undefined || header === '') return null;
    const value = Number(header);
    return Number.isSafeInteger(value) && value >= 0 ? value : null;
  };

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
        request.liveVersion = parseVersion(response.headers?.get?.('x-live-version'));
        return response.json();
      })
      .then(data => {
        if (!data || typeof data.connected !== 'boolean') throw new Error('Invalid playback status');
        if (inFlight === request) {
          if (request.liveVersion !== null) {
            lastPlaybackVersion = request.liveVersion;
          }
          publish(data, request.startedAt, request.ratingVersion);
        }
      })
      .catch(() => {
        if (inFlight !== request) return;
        // Retain the song for the persistent card without publishing a live sample.
        publish({connected: !!bridgeSnapshot?.connected,
          last_known_player: bridgeSnapshot?.connected &&
            (bridgeSnapshot.now_playing || bridgeSnapshot.last_known_player),
          resumable_player: bridgeSnapshot?.resumable_player,
          radio: !!bridgeSnapshot?.radio,
          radio_ready: !!bridgeSnapshot?.radio_ready,
          ratingVersion: bridgeSnapshot?.ratingVersion});
        if (active) refreshSoon(2000);
      })
      .finally(() => {
        clearTimeout(deadline);
        if (inFlight === request) {
          inFlight = null;
          const stale = active && lastPlaybackVersion !== null && serverPlaybackVersion !== null &&
              serverPlaybackVersion > lastPlaybackVersion;
          const runNext = active && (pendingRefresh || stale);
          pendingRefresh = false;
          const done = resolveQueued;
          resolveQueued = null;
          queuedPromise = null;
          if (runNext) {
            const next = fetchStatus();
            if (done) next.finally(done);
          } else {
            done?.();
          }
        }
      });
    return request.promise;
  }

  function cancelFollowUp() {
    if (followUp !== null) clearTimeout(followUp);
    followUp = null;
  }

  function cancelReconnect() {
    if (reconnectTimer !== null) clearTimeout(reconnectTimer);
    reconnectTimer = null;
  }

  function sendSubscribe(ws, enabled) {
    if (ws?.readyState === WebSocket.OPEN) {
      try { ws.send(JSON.stringify({type: 'subscribe', radio: !!enabled})); } catch (_) {}
    }
  }

  function scheduleReconnect() {
    if (!active || reconnectTimer !== null) return;
    const delay = reconnectDelay;
    reconnectDelay = Math.min(5000, reconnectDelay * 2);
    reconnectTimer = setTimeout(() => {
      reconnectTimer = null;
      connectSocket();
    }, delay);
  }

  function connectSocket() {
    if (!active || socket || typeof WebSocket !== 'function' || !location?.host) return;
    cancelReconnect();
    const protocol = location.protocol === 'https:' ? 'wss:' : 'ws:';
    let current;
    try {
      current = socket = new WebSocket(`${protocol}//${location.host}/live/ws`);
    } catch (_) {
      socket = null;
      scheduleReconnect();
      return;
    }
    current.addEventListener('open', () => {
      if (socket !== current) return;
      const reconnecting = hadOpened || reconnectDelay > 250;
      hadOpened = true;
      reconnectDelay = 250;
      if (radioSubscribed) sendSubscribe(current, true);
      if (reconnecting) {
        refresh();
        if (radioSubscribed) window.dispatchEvent(new CustomEvent('radio-live-update'));
      }
    });
    current.addEventListener('message', event => {
      if (socket !== current) return;
      let message;
      try { message = JSON.parse(event.data); } catch (_) { return; }
      if (message?.type === 'hello') {
        const version = parseVersion(message.playback);
        if (version !== null) {
          serverPlaybackVersion = version;
          if (lastPlaybackVersion !== null && version > lastPlaybackVersion) refresh();
        }
      } else if (message?.type === 'subscribed') {
        const version = parseVersion(message.radio);
        if (version !== null) {
          serverRadioVersion = version;
          if (radioSubscribed && lastRadioVersion !== null && version > lastRadioVersion) {
            window.dispatchEvent(new CustomEvent('radio-live-update'));
          }
        }
      } else if (message?.type === 'playback') {
        refresh();
      } else if (message?.type === 'radio') {
        window.dispatchEvent(new CustomEvent('radio-live-update'));
      }
    });
    current.addEventListener('close', () => {
      if (socket !== current) return;
      socket = null;
      if (active) scheduleReconnect();
    });
    current.addEventListener('error', () => {
      if (socket === current && current.readyState !== WebSocket.CLOSED) {
        try { current.close(); } catch (_) {}
      }
    });
  }

  function subscribeRadio(enabled) {
    const want = !!enabled;
    if (radioSubscribed === want) return;
    radioSubscribed = want;
    if (!want) serverRadioVersion = null;
    sendSubscribe(socket, want);
  }

  function noteRadioVersion(headerValue) {
    const version = parseVersion(headerValue);
    if (version === null) return;
    lastRadioVersion = version;
    if (active && radioSubscribed && serverRadioVersion !== null && serverRadioVersion > version) {
      window.dispatchEvent(new CustomEvent('radio-live-update'));
    }
  }

  function refresh() {
    cancelFollowUp();
    if (!inFlight) return fetchStatus();
    pendingRefresh = true;
    if (!queuedPromise) {
      queuedPromise = new Promise(resolve => { resolveQueued = resolve; });
    }
    return queuedPromise;
  }

  function refreshSoon(delayMs = 250) {
    cancelFollowUp();
    followUp = setTimeout(() => {
      followUp = null;
      refresh();
    }, delayMs);
  }

  function start() {
    if (active) return;
    active = true;
    hadOpened = false;
    reconnectDelay = 250;
    connectSocket();
    refresh();
  }

  function stop() {
    active = false;
    cancelReconnect();
    const current = socket;
    socket = null;
    if (current) {
      try { current.close(); } catch (_) {}
    }
    cancelFollowUp();
    const request = inFlight;
    inFlight = null;
    pendingRefresh = false;
    const done = resolveQueued;
    resolveQueued = null;
    queuedPromise = null;
    done?.();
    request?.controller.abort();
    stopProgressTimer();
    if (expiry !== null) clearTimeout(expiry);
    expiry = null;
    sample = null;
    lastPlaybackVersion = null;
    serverPlaybackVersion = null;
    lastRadioVersion = null;
    serverRadioVersion = null;
    emitProgress();
  }

  window.playbackStatus = {snapshot: null, start, refresh, refreshSoon, stop, progress, subscribeRadio, noteRadioVersion};
  window.addEventListener('tv-playback-state', () => publish(bridgeSnapshot || {connected: false}));
  window.addEventListener('pagehide', stop);
  window.addEventListener('pageshow', start);
  document.addEventListener('visibilitychange', () => {
    if (document.hidden) {
      stopProgressTimer();
    } else if (active) {
      if (!socket) {
        cancelReconnect();
        reconnectDelay = 250;
        connectSocket();
      }
      refresh();
      startProgressTimer();
    }
  });
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', start, {once: true});
  else start();
})();
