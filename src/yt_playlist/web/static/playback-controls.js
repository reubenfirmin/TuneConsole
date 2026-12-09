// Document-wide keyboard and browser media bindings.
(function () {
  if (window.__playbackBindings) return;
  window.__playbackBindings = true;
  const controller = window.playbackController;

  document.addEventListener('keydown', event => {
    if (event.defaultPrevented || event.isComposing ||
        event.altKey || event.ctrlKey || event.metaKey || event.shiftKey) return;
    const media = {MediaPlayPause: 'toggle', MediaPlay: 'play', MediaPause: 'pause', MediaTrackNext: 'next'};
    let action = media[event.key];
    const space = !action && (event.code === 'Space' || event.key === ' ');
    const onSelectedTab = space && event.target?.closest?.('[role="tab"][aria-selected="true"]');
    const onTrackPlay = space && event.target?.closest?.('button.pl-play');
    if (event.repeat) {
      // A repeated keydown can rearm the native button click on keyup.
      if (onSelectedTab || onTrackPlay) event.preventDefault();
      return;
    }
    if (space) {
      // A selected tab can keep focus after navigation. Space can then control playback.
      if (!onSelectedTab && !onTrackPlay && event.target?.closest?.('input, textarea, select, button, summary, audio, video, '
          + '[contenteditable]:not([contenteditable="false"]), '
          + '[role="button"], [role="textbox"], [role="combobox"], [role="slider"], '
          + '[role="checkbox"], [role="switch"], [role="tab"], [role="menuitem"]')) return;
      action = 'toggle';
    }
    if (action && controller.command(action)) event.preventDefault();
  });

  const session = window.navigator?.mediaSession;
  function updateMedia() {
    if (!session) return;
    const playing = controller.mediaState();
    session.playbackState = playing && typeof playing.paused === 'boolean' ?
      (playing.paused ? 'paused' : 'playing') : 'none';
    if (window.MediaMetadata) session.metadata = playing ?
      new window.MediaMetadata({title: playing.title || '', artist: playing.artist || ''}) : null;
  }
  if (session) {
    for (const [name, action] of [['play','play'], ['pause','pause'], ['nexttrack','next']]) {
      try { session.setActionHandler(name, () => controller.command(action)); }
      catch (_) { /* Browsers can support only a subset of media actions. */ }
    }
    window.addEventListener('bridge-status', updateMedia);
    window.addEventListener('tv-playback-state', updateMedia);
    window.addEventListener('playback-state', updateMedia);
    updateMedia();
  }
})();
// Route every YouTube Music play/open link through the extension so it plays in the EXISTING YouTube
// Music tab (in the background, you stay on TuneConsole). A bridge failure must not create another
// player that cannot stop the existing music. Ctrl/meta/middle-click still open a new tab.
function tcPlaybackError(message) {
  console.debug('[Playback] operation not confirmed', message);
  // Read the existing player state; never repeat an uncertain play/toggle.
  window.playbackStatus?.refresh();
}
window.tcPlaybackError = tcPlaybackError;

function tcPlay(url, {signal} = {}) {
  const requestId = window.tcPlaybackRequestSequence = (window.tcPlaybackRequestSequence || 0) + 1;
  window.dispatchEvent(new CustomEvent('playback-requested', {detail: {url, requestId}}));
  const failed = () => {
    window.dispatchEvent(new CustomEvent('playback-settled', {detail: {requestId, ok: false}}));
    tcPlaybackError('Couldn’t start playback. Check that TuneConsole and its browser extension are connected, then try again.');
    return false;
  };
  return window.playbackController.playUrl(url, {signal}).then(d => {
    if (!d || !d.ok) return failed();
    window.dispatchEvent(new CustomEvent('playback-settled', {detail: {requestId, ok: true}}));
    document.getElementById('playback-error')?.remove();
    window.playbackStatus?.refresh();
    if (d.tv_url && requestId === window.tcPlaybackRequestSequence) window.location.assign(d.tv_url);
    return true;
  }).catch(failed);
}
window.tcPlay = tcPlay;

// Ordinary track controls choose a recording. The server resolves its available
// audio source; pages and menus do not choose a different workflow for files.
async function tcPlaySong(song) {
  if (song.searchQuery) return tcPlayMusic({video_id: song.video_id, query: song.searchQuery,
    action_id: crypto.randomUUID()}, null, '/search/songs/play');
  const recording = song.recording_id || song.recordingId;
  if (!recording) {
    const video = song.video_id || song.videoId;
    if (!video) throw new Error('Track identity is missing');
    if (!await tcPlay('https://music.youtube.com/watch?v=' + encodeURIComponent(video)))
      throw new Error('Playback was not confirmed');
    return;
  }
  return tcPlayMusic({kind: 'track', id: recording});
}
window.tcPlaySong = tcPlaySong;
// Use the same TrackThumbnail markup as server and Alpine-rendered views.
window.trackThumbnail = (song, css = '', onPlay = null) => {
  const node = document.getElementById('track-thumbnail-template').content.firstElementChild.cloneNode(true);
  if (css) node.classList.add(...css.split(/\s+/).filter(Boolean));
  const image = song.thumbnail || song.artwork;
  if (image) {
    const art = document.createElement('img');
    Object.assign(art, {className: 'pl-thumb', src: image, alt: '', loading: 'lazy', referrerPolicy: 'no-referrer'});
    art.setAttribute('onerror', 'this.remove()');
    node.insertBefore(art, node.querySelector('.pl-play'));
  }
  let play = node.querySelector('.pl-play');
  play.setAttribute('aria-label', 'Play ' + (song.title || song.name || 'song'));
  play.title = play.getAttribute('aria-label');
  const recording = song.recording_id || song.recordingId;
  const video = song.video_id || song.videoId;
  if (recording || onPlay) {
    const button = document.createElement('button');
    button.type = 'button';
    button.className = play.className;
    button.setAttribute('aria-label', play.getAttribute('aria-label'));
    button.title = play.title;
    button.append(...play.childNodes);
    play.replaceWith(button);
    play = button;
    if (onPlay) play.addEventListener('click', event => { event.stopPropagation(); onPlay(); });
    else play.dataset.playbackQueue = JSON.stringify({kind: 'track', id: recording});
  } else if (video) play.href = 'https://music.youtube.com/watch?v=' + encodeURIComponent(video);
  else play.remove();
  return node;
};
async function tcPlayMusic(request, album = null, endpoint = '/api/music/play') {
  const requestId = window.tcPlaybackRequestSequence = (window.tcPlaybackRequestSequence || 0) + 1;
  window.dispatchEvent(new CustomEvent('playback-requested', {detail: {requestId}}));
  const listening = album && request.kind === 'album' ? {...album, id: request.id} : null;
  if (listening) window.dispatchEvent(new CustomEvent('album-listening-requested', {detail: listening}));
  const response = await fetch(endpoint, {
    method: 'POST', signal: AbortSignal.timeout(12000), headers: {'Content-Type': 'application/json'},
    body: JSON.stringify(request),
  });
  const result = await response.json();
  if (!response.ok || !['playing', 'dispatched'].includes(result.status)) throw new Error('Playback dispatch failed');
  if (listening && requestId === window.tcPlaybackRequestSequence) {
    window.dispatchEvent(new CustomEvent('album-play-started', {detail: listening}));
  }
}
window.tcPlayMusic = tcPlayMusic;
function tcPlayPlaylist(id, startIndex = 0) {
  return tcPlayMusic({kind: 'playlist', id, start_index: startIndex});
}
window.tcPlayPlaylist = tcPlayPlaylist;
// Capture phase so recording play buttons inside modals carrying @click.stop still trigger.
if (!window.__musicPlayBound) {
  window.__musicPlayBound = true;
  document.addEventListener('click', async event => {
    const button = event.target.closest?.('[data-playback-queue]');
    if (!button || button.disabled || button.getAttribute('aria-disabled') === 'true') return;
    event.preventDefault();
    // Keep keyboard focus on the ordinary play control during the request.
    button.setAttribute('aria-disabled', 'true');
    try {
      const request = JSON.parse(button.dataset.playbackQueue);
      if (request.kind === 'track' && button.closest('#music-search')) {
        Object.assign(request, {origin: 'search', action_id: crypto.randomUUID()});
      }
      await tcPlayMusic(request,
        button.dataset.albumListening ? JSON.parse(button.dataset.albumListening) : null);
    }
    catch (error) { console.debug('Playback was not confirmed', error); }
    finally { button.removeAttribute('aria-disabled'); }
  }, true);
}
// Capture phase (the `true` below) so we run BEFORE the target's own handlers: some play links live
// inside modals and carry @click.stop, which would hide the click from a normal bubble listener.
if (!window.__ytLinkBound) {
window.__ytLinkBound = true;
document.addEventListener('click', function (e) {
  if (e.defaultPrevented || e.button !== 0 || e.ctrlKey || e.metaKey || e.shiftKey || e.altKey) return;
  var a = e.target.closest && e.target.closest('a[href*="music.youtube.com/"]');
  if (!a) return;
  // Informational opens (a song title, "open it on YouTube Music"): you want to LOOK at it, not start
  // it. Leave the link alone so the browser honours target="_blank" and whatever is playing in the
  // YouTube Music tab keeps playing. Play controls carry no marker and still route to that tab.
  if (a.hasAttribute('data-yt-info')) return;
  var u;
  // SVG anchors expose .href as an SVGAnimatedString; the attribute works for both namespaces.
  try { u = new URL(a.getAttribute('href'), location.href); } catch (err) { return; }
  if (u.hostname !== 'music.youtube.com') return;
  // Any content path (watch / playlist / browse / channel / ...) routes to the existing tab. Only the
  // bare origin (the "sign in" link) is left to open normally so you can actually see the sign-in page.
  if (u.pathname === '/' || u.pathname === '') return;
  e.preventDefault();
  if (a.dataset.albumListening) playAlbumLink(a);
  else tcPlay(u.href);
}, true);
}

