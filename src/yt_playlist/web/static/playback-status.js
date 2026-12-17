// One ordered stream for the whole document. The server sends current state
// on connection, On Air subscription and each subsequent change.
(function () {
  if (window.playbackStatus) return;
  let active = false, socket = null, reconnectTimer = null, reconnectDelay = 250;
  let radioSubscribed = false, maintenanceSubscribed = false, syncSubscribed = false, progressTimer = null, sample = null;
  const clock = () => window.performance?.now() ?? Date.now();

  function progress() {
    if (!sample) return null;
    let {videoId, position, duration} = sample;
    if (position !== null && !sample.paused) {
      position += sample.age + Math.max(0, clock() - sample.receivedAt) / 1000;
      if (duration !== null) position = Math.min(position, duration);
    }
    return {videoId, position, duration};
  }

  function stopProgressTimer() {
    if (progressTimer !== null) clearInterval(progressTimer);
    progressTimer = null;
  }

  function refreshTvSample() {
    const tv = window.tvPlaybackControls;
    if (!tv?.active()) return;
    const playing = tv.snapshot();
    sample = playing?.video_id ? {
      videoId: playing.video_id,
      position: Number.isFinite(playing.position) && playing.position >= 0 ? playing.position : null,
      duration: Number.isFinite(playing.duration) && playing.duration > 0 ? playing.duration : null,
      paused: playing.paused !== false || playing.advancing === false || playing.output_ready === false ||
        playing.ended === true || playing.muted || playing.tab_muted,
      receivedAt: clock(),
      age: Number.isFinite(playing.snapshot_age) ? Math.max(0, playing.snapshot_age) : 0,
    } : null;
    if (status.snapshot) {
      status.snapshot = {...status.snapshot, now_playing: playing};
    }
    emitProgress();
  }
  function emitProgress() {
    const current = progress();
    window.dispatchEvent(new CustomEvent('playback-progress', {detail: current}));
    if (document.hidden || !sample || sample.paused || current.position === null ||
        (current.duration !== null && current.position >= current.duration)) {
      stopProgressTimer();
    } else if (progressTimer === null) {
      progressTimer = setInterval(emitProgress, 100);
    }
  }

  function render() {
    let data = status.audioSnapshot || {connected: false};
    const tv = window.tvPlaybackControls;
    if (tv?.active()) data = {...data, connected: true, now_playing: tv.snapshot(),
      resumable_player: null, radio: false, radio_ready: false};
    const playing = data.connected && data.now_playing;
    sample = playing?.video_id ? {
      videoId: playing.video_id,
      position: Number.isFinite(playing.position) && playing.position >= 0 ? playing.position : null,
      duration: Number.isFinite(playing.duration) && playing.duration > 0 ? playing.duration : null,
      paused: playing.paused !== false || playing.advancing === false || playing.output_ready === false ||
        playing.ended === true || playing.muted || playing.tab_muted,
      receivedAt: clock(),
      age: Number.isFinite(playing.snapshot_age) ? Math.max(0, playing.snapshot_age) : 0,
    } : null;
    status.snapshot = data;
    emitProgress();
    window.dispatchEvent(new CustomEvent('bridge-status', {detail: data}));
  }

  function sendSubscription() {
    if (socket?.readyState === WebSocket.OPEN) {
      socket.send(JSON.stringify({type: 'subscribe', radio: radioSubscribed}));
    }
  }

  function subscribeRadio(enabled) {
    if (radioSubscribed === enabled) return;
    radioSubscribed = enabled;
    if (socket) sendSubscription();
  }

  function subscribeMaintenance(enabled) {
    if (maintenanceSubscribed === enabled) return;
    maintenanceSubscribed = enabled;
    if (socket?.readyState === WebSocket.OPEN) {
      socket.send(JSON.stringify({type: 'subscribe', maintenance: maintenanceSubscribed}));
    }
  }

  function subscribeSync(enabled) {
    if (syncSubscribed === enabled) return;
    syncSubscribed = enabled;
    if (socket?.readyState === WebSocket.OPEN) {
      socket.send(JSON.stringify({type: 'subscribe', sync: syncSubscribed}));
    }
  }

  function isConnected() {
    return socket?.readyState === WebSocket.OPEN;
  }

  function sendLocalLevels(localId, playId, levels) {
    if (isConnected()) socket.send(JSON.stringify({type: 'playback-levels', localId, playId, levels}));
  }

  function sendHeartbeat(page) {
    if (socket?.readyState === WebSocket.OPEN) {
      socket.send(JSON.stringify({type: 'heartbeat', page: page || ''}));
      return true;
    }
    return false;
  }

  function reconnect() {
    if (!active || reconnectTimer !== null) return;
    reconnectTimer = setTimeout(connect, reconnectDelay);
    reconnectDelay = Math.min(5000, reconnectDelay * 2);
  }

  function connect() {
    reconnectTimer = null;
    if (!active || socket || typeof WebSocket !== 'function' || !location.host) return;
    const protocol = location.protocol === 'https:' ? 'wss:' : 'ws:';
    try {
      socket = new WebSocket(`${protocol}//${location.host}/live/ws`);
    } catch (_) {
      reconnect();
      return;
    }
    const current = socket;
    current.addEventListener('open', () => {
      if (socket === current) window.dispatchEvent(new CustomEvent('playback-socket-open'));
      if (socket === current && radioSubscribed) sendSubscription();
      if (socket === current && maintenanceSubscribed) {
        socket.send(JSON.stringify({type: 'subscribe', maintenance: true}));
      }
      if (socket === current && syncSubscribed) {
        socket.send(JSON.stringify({type: 'subscribe', sync: true}));
      }
    });
    current.addEventListener('message', event => {
      if (socket !== current) return;
      let message;
      try { message = JSON.parse(event.data); } catch (_) { return; }
      const data = message?.state;
      if (!data) return;
      if (message.type === 'playback' && typeof data.connected === 'boolean') {
        reconnectDelay = 250;
        data.ratingVersion = window.tcRatings?.version() ?? 0;
        status.audioSnapshot = data;
        window.tvPlaybackControls?.observeAudio?.(data, clock());
        window.playbackController?.observeYouTube(data, clock());
        render();
      } else if (message.type === 'playback-levels') {
        window.dispatchEvent(new CustomEvent('playback-levels', {detail: data}));
      } else if (message.type === 'radio' && radioSubscribed) {
        window.dispatchEvent(new CustomEvent('radio-live-update', {detail: data}));
      } else if (message.type === 'maintenance' && maintenanceSubscribed) {
        window.dispatchEvent(new CustomEvent('maintenance-status', {detail: data}));
      } else if (message.type === 'sync' && syncSubscribed) {
        window.dispatchEvent(new CustomEvent('sync-status', {detail: data}));
      }
    });
    current.addEventListener('close', () => {
      if (socket !== current) return;
      socket = null;
      const last = status.audioSnapshot;
      if (last) {
        status.audioSnapshot = {...last, now_playing: null,
          last_known_player: last.now_playing || last.last_known_player};
        render();
      }
      reconnect();
    });
  }

  function start() {
    if (active) return;
    active = true;
    connect();
  }

  function stop() {
    active = false;
    clearTimeout(reconnectTimer);
    reconnectTimer = null;
    const current = socket;
    socket = null;
    current?.close();
    stopProgressTimer();
    sample = null;
    status.audioSnapshot = null;
    emitProgress();
  }

  // A click on a freshly opened page can precede the first socket frame.
  function currentAudio() {
    if (status.audioSnapshot) return status.audioSnapshot;
    return new Promise((resolve, reject) => {
      const timeout = setTimeout(() => {
        window.removeEventListener('bridge-status', ready);
        reject(new Error('Playback state unavailable'));
      }, 3500);
      function ready() {
        if (!status.audioSnapshot) return;
        clearTimeout(timeout);
        window.removeEventListener('bridge-status', ready);
        resolve(status.audioSnapshot);
      }
      window.addEventListener('bridge-status', ready);
    });
  }

  const status = window.playbackStatus = {snapshot: null, audioSnapshot: null, currentAudio,
    start, stop, progress, subscribeRadio, subscribeMaintenance, subscribeSync, isConnected, sendHeartbeat, sendLocalLevels};
  window.addEventListener('tv-playback-state', render);
  window.addEventListener('tv-playback-progress', refreshTvSample);
  window.addEventListener('pagehide', stop);
  window.addEventListener('pageshow', start);
  document.addEventListener('visibilitychange', () => {
    if (document.hidden) stopProgressTimer();
    else if (active) emitProgress();
  });
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', start, {once: true});
  else start();
})();
