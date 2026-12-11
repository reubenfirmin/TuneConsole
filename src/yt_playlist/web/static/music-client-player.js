// Local MCP requests use the same player and source adapters as a UI click.
(() => {
  let socket, retry, closed = false;
  const visibility = () => {
    if (socket?.readyState === WebSocket.OPEN) {
      socket.send(JSON.stringify({type: 'visibility', visible: document.visibilityState === 'visible'}));
    }
  };
  let protectedPlaylist;
  const playback = (force = false) => {
    if (socket?.readyState !== WebSocket.OPEN) return;
    const playlist = window.playbackController.state()?.entry.playlistId ?? null;
    if (force || playlist !== protectedPlaylist) {
      socket.send(JSON.stringify({type: 'playback', playlist}));
      protectedPlaylist = playlist;
    }
  };
  function connect() {
    if (closed) return;
    const current = socket = new WebSocket(`${location.protocol === 'https:' ? 'wss:' : 'ws:'}//${location.host}/api/music/player`);
    current.addEventListener('open', () => { visibility(); playback(true); });
    current.addEventListener('message', async event => {
      const command = JSON.parse(event.data);
      let status = 'unavailable';
      let radio;
      try {
        if (command.radio_request) {
          radio = await window.playbackController.startRadio(command.radio_request, () => { status = 'busy'; });
        } else {
          await window.playbackController.play(command.entries, 0, () => { status = 'busy'; });
        }
        const state = window.playbackController.state();
        const expected = radio?.entries?.[0] || command.entries[0];
        const matches = expected && (expected.occurrenceId
          ? state?.entry.occurrenceId === expected.occurrenceId && state?.entry.playlistId === expected.playlistId
          : expected.recordingId ? state?.entry.recordingId === expected.recordingId
          : state?.entry.source === expected.source &&
            (expected.source === 'local' ? state.entry.mediaUrl === expected.mediaUrl : state.entry.videoId === expected.videoId));
        // YouTube Play returns after dispatch. Its independent observation
        // may arrive later. Report dispatch separately from actual playback;
        // local playback still starts before returning, including its confirmed
        // handoff from every Music tab.
        const dispatched = state?.entry.source === 'youtube' && state.starting && !state.pauseRequested;
        if (status !== 'busy' && matches && !state.failed) {
          if (dispatched) status = 'dispatched';
          else if (!state.starting && !state.paused) status = 'playing';
        }
      } catch (error) {
        console.debug('Local client playback was not confirmed', error);
      }
      if (current.readyState === WebSocket.OPEN) {
        const entry = window.playbackController.state()?.entry;
        current.send(JSON.stringify({id: command.id, status, source: entry?.source,
          video_id: entry?.videoId, source_id: entry?.sourceId,
          ...(radio?.ok ? {episode_id: radio.episode_id, playlist_id: radio.local_id} : {})}));
      }
    });
    current.addEventListener('close', () => {
      if (!closed) retry = setTimeout(connect, 3000);
    });
    current.addEventListener('error', () => current.close());
  }
  document.addEventListener('visibilitychange', visibility);
  window.addEventListener('playback-state', () => playback());
  window.addEventListener('pagehide', () => { closed = true; clearTimeout(retry); socket?.close(); });
  window.addEventListener('pageshow', event => { if (event.persisted) { closed = false; connect(); } });
  connect();
})();
