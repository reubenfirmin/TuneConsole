// Album controls consume the document's player and issue its existing commands.
function announceAlbumListening(element, name) {
  if (!element.dataset.albumListening) return;
  element.dispatchEvent(new CustomEvent(name, {bubbles: true,
    detail: JSON.parse(element.dataset.albumListening)}));
}

function playPrivateAlbum(element, url, showArtwork = true) {
  // tcPlay announces the new selection synchronously. Register its own
  // artwork request after that event has cleared the previous one.
  const result = window.tcPlay(url);
  if (!showArtwork) return result;
  const requestId = window.tcPlaybackRequestSequence;
  announceAlbumListening(element, 'album-listening-requested');
  return result.then(ok => {
    if (ok && requestId === window.tcPlaybackRequestSequence) {
      announceAlbumListening(element, 'album-play-started');
    }
  });
}

function startAlbum(element, browse, opportunityId) {
  return window.playbackController.switchSource(() => {
    announceAlbumListening(element, 'album-listening-requested');
    return htmx.ajax('POST', '/album/play', {source: element, swap: 'none',
      values: {browse_id: browse, opportunity_id: opportunityId}});
  }).catch(window.tcPlaybackError);
}

function playAlbumLink(element) {
  const album = JSON.parse(element.dataset.albumListening);
  if (album.browse.startsWith('FEmusic_library_privately_owned_release_detail')) {
    return playPrivateAlbum(element, element.href);
  }
  return startAlbum(element, album.browse);
}

function activeAlbumContext() {
  const status = window.playbackController?.nativeStatus?.();
  const song = status?.connected && (status.now_playing || status.resumable_player);
  let sourceOrigin = null, sourceBrowse = null;
  if (song?.video_id && song.source?.kind === 'album' && song.source.url) {
    const source = new URL(song.source.url, location.href);
    sourceOrigin = source.origin;
    sourceBrowse = source.searchParams.get('browse');
  }
  return {song, sourceOrigin, sourceBrowse};
}

function albumPlayback(browse, playlist = '', fallback = '') {
  return {
    active: false,
    playing: false,
    busy: false,
    init() { this.apply(); },
    apply(context = activeAlbumContext()) {
      const {song, sourceOrigin, sourceBrowse} = context;
      let same = false;
      if (song?.video_id) {
        if (playlist && song.playlist_ytm_id) same = song.playlist_ytm_id === playlist;
        else if (sourceOrigin !== null) same = sourceOrigin === location.origin && sourceBrowse === browse;
      }
      this.active = same;
      this.playing = same && song.paused === false;
    },
    async play(button) {
      if (this.busy) return;
      this.apply();
      const announce = name => announceAlbumListening(button, name);
      if (!this.playing && button.dataset.onboardingAlbum === browse) {
        button.dispatchEvent(new CustomEvent('onboarding-album-play', {bubbles: true}));
      }
      this.busy = true;
      try {
        if (this.active) {
          const status = window.playbackController.nativeStatus();
          const song = status.now_playing || status.resumable_player;
          const resume = !this.playing;
          const task = window.playbackController.command('toggle', song.video_id);
          if (task) {
            if (resume) announce('album-listening-requested');
            if (await task && resume) announce('album-play-started');
            return;
          }
        }
        // Privately owned releases have no audioPlaylistId.
        if (fallback) await playPrivateAlbum(button, fallback);
        else await startAlbum(button, browse, button.dataset.opportunityId);
      } finally {
        this.busy = false;
      }
    },
  };
}

// One document listener serves album controls, including rows that have no
// Alpine state. Keeping a scope and two window listeners per album made large
// library lists expensive to enter and leave.
if (typeof document !== 'undefined') (() => {
  const controls = new WeakMap();
  function control(button) {
    if (!controls.has(button)) {
      const album = JSON.parse(button.dataset.albumListening);
      controls.set(button, {album, state: albumPlayback(album.browse, album.playlist,
        button.dataset.albumFallback)});
    }
    return controls.get(button);
  }
  function render(button) {
    const {album, state} = control(button);
    const label = (state.playing ? 'Pause ' : 'Play ') + album.title;
    if (button.title !== label) {
      button.title = label;
      button.setAttribute('aria-label', label);
      button.querySelector('[data-album-play-icon]').style.display = state.playing ? 'none' : '';
      button.querySelector('[data-album-pause-icon]').style.display = state.playing ? '' : 'none';
      const text = button.querySelector('[data-album-play-label]');
      if (text) text.textContent = state.playing ? 'Pause album' : 'Play album';
    }
    button.disabled = state.busy;
  }
  function refresh() {
    const buttons = document.querySelectorAll('[data-album-play]');
    if (!buttons.length) return;
    const context = activeAlbumContext();
    for (const button of buttons) {
      control(button).state.apply(context);
      render(button);
    }
  }
  document.addEventListener('click', async event => {
    const button = event.target.closest('[data-album-play]');
    if (!button || button.disabled) return;
    const task = control(button).state.play(button);
    render(button);
    try { await task; }
    catch (error) { window.tcPlaybackError(error); }
    finally { render(button); }
  });
  document.addEventListener('alpine:initialized', refresh);
  document.addEventListener('htmx:load', refresh);
  window.addEventListener('bridge-status', refresh);
  window.addEventListener('playback-state', refresh);
})();
