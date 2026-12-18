// A suggestion-add response stages its table row in a <template>. Moving it here avoids the browser's
// special table parser relocating a bare out-of-band <tr>, while keeping the original grid tile as a
// fixed-size vacancy so the remaining suggestions do not reflow.
document.addEventListener('htmx:afterSwap', (e) => {
  const target = e.detail?.target;
  const tile = target?.closest && target.closest('.tile-suggest');
  const result = tile && tile.querySelector('.suggestion-add-result');
  if (!result) return;
  const template = result.querySelector('.suggestion-track-row');
  const body = document.getElementById('playlist-track-body');
  if (!template || !body) return;
  const row = template.content.firstElementChild;
  if (!row) return;
  body.appendChild(row);
  htmx.process(row);
  const count = document.getElementById('playlist-track-count');
  if (count) count.textContent = result.dataset.trackCount;
  tile.classList.remove('suggestion-departing');
  tile.classList.add('suggestion-vacancy');
  tile.setAttribute('aria-hidden', 'true');
  document.dispatchEvent(new CustomEvent('playlist-track-added'));
});

// On a track-list page (playlist, album), highlight the playing recording occurrence.
// Native YouTube playback falls back to video identity and then title/artist.
// Metadata enrichment has its own loop, independent of
// playback status, so it continues while the player is disconnected or another list is playing.
(function () {
  if (window.__trackPlaybackBound) return;
  window.__trackPlaybackBound = true;
  function norm(s) {
    return (s || '').normalize('NFKC').toLowerCase()
      .replace(/[^\p{L}\p{N}]+/gu, ' ').trim();
  }
  function rowByVid(vid) {
    var sel = window.CSS && CSS.escape ? CSS.escape(vid) : vid;
    return document.querySelector('tr[data-vid="' + sel + '"]');
  }
  var metaDone = false, metadataTable = null, metadataRequest = null, playsRequest = null;
  var metadataRevision = 0, readsActive = true;
  var cellsTimer = null, playsTimer = null, cellsDelay = 0, playsDelay = 0, playsFailed = false;
  var lastCellsFeedbackVersion = null, unchangedCells = 0, lastPlayedVideoId = null;
  function stopTimers() {
    if (cellsTimer !== null) { clearInterval(cellsTimer); cellsTimer = null; cellsDelay = 0; }
    if (playsTimer !== null) { clearInterval(playsTimer); playsTimer = null; playsDelay = 0; }
  }
  function isActivelyPlaying() {
    var snap = window.playbackStatus?.snapshot;
    return Boolean(snap?.connected && snap.now_playing && snap.now_playing.paused === false);
  }
  function pageHasPlayingTrack() {
    if (!isActivelyPlaying()) return false;
    var rows = Array.from(document.querySelectorAll('tr[data-vid]')).filter(row => !row.closest('.radio-playlist'));
    if (rows.some(row => row.classList.contains('now-playing'))) return true;
    var vid = window.playbackStatus?.snapshot?.now_playing?.video_id;
    return Boolean(vid && rows.some(row => row.getAttribute('data-vid') === vid));
  }
  function hasPendingCellHints() {
    return typeof document.querySelector === 'function' && Boolean(document.querySelector('tr[data-vid] .ghint'));
  }
  function nextCellsDelay() {
    if (unchangedCells <= 0) return 2500;
    if (unchangedCells === 1) return 5000;
    if (unchangedCells === 2) return 10000;
    if (unchangedCells === 3) return 30000;
    return 0;
  }
  function syncTimers() {
    if (!readsActive || document.hidden) { stopTimers(); return; }
    var hasPlaylist = /^\/playlist\/(\d+)/.test(location.pathname) && !!document.querySelector('tr[data-vid]');
    var wantedCells = (hasPlaylist && !metaDone) ? nextCellsDelay() : 0;
    if (wantedCells > 0) {
      if (cellsTimer === null || cellsDelay !== wantedCells) {
        if (cellsTimer !== null) clearInterval(cellsTimer);
        cellsDelay = wantedCells;
        cellsTimer = setInterval(refreshCells, wantedCells);
      }
    } else if (cellsTimer !== null) {
      clearInterval(cellsTimer); cellsTimer = null; cellsDelay = 0;
    }
    var hasPlays = typeof document.querySelector === 'function' && !!document.querySelector('tr[data-vid]:has(.track-plays)');
    var wantedPlays = hasPlays && (pageHasPlayingTrack() || playsFailed) ? 2500 : 0;
    if (wantedPlays > 0) {
      if (playsTimer === null || playsDelay !== wantedPlays) {
        if (playsTimer !== null) clearInterval(playsTimer);
        playsDelay = wantedPlays;
        playsTimer = setInterval(refreshPlays, wantedPlays);
      }
    } else if (playsTimer !== null) {
      clearInterval(playsTimer); playsTimer = null; playsDelay = 0;
    }
  }
  function cancelReads() {
    readsActive = false;
    playsFailed = false;
    stopTimers();
    metadataRevision++; metaDone = false; unchangedCells = 0; lastCellsFeedbackVersion = null;
    metadataRequest?.abort(); metadataRequest = null;
    playsRequest?.abort(); playsRequest = null;
  }
  window.addEventListener('app-page-leaving', cancelReads);
  window.addEventListener('pagehide', cancelReads);
  document.addEventListener('playlist-track-added', function () {
    metadataRevision++;
    metaDone = false; unchangedCells = 0; lastCellsFeedbackVersion = null;
    refreshCells();
    highlightCurrent();
    syncTimers();
  });
  window.addEventListener('song-metadata-updated', function () {
    unchangedCells = 0; lastCellsFeedbackVersion = null; syncTimers();
    document.body.dispatchEvent(new CustomEvent('playlist-metadata-changed'));
  });
  window.addEventListener('bridge-status', function () {
    highlightCurrent();
    var vid = isActivelyPlaying() ? (window.playbackStatus?.snapshot?.now_playing?.video_id || null) : null;
    if (vid !== lastPlayedVideoId) {
      var previous = lastPlayedVideoId;
      lastPlayedVideoId = vid;
      if ((vid && rowByVid(vid)) || (previous && rowByVid(previous)) || pageHasPlayingTrack()) {
        refreshPlays();
      }
    }
    syncTimers();
  });
  document.addEventListener('visibilitychange', function () {
    if (document.hidden) {
      stopTimers();
      return;
    }
    if (!readsActive) return;
    unchangedCells = 0;
    if (hasPendingCellHints()) refreshCells();
    if (pageHasPlayingTrack() || playsFailed) refreshPlays();
    syncTimers();
  });

  // Returns true if the now-playing track is one of the rows on this page.
  function highlight(np) {
    var rows = Array.from(document.querySelectorAll('tr[data-vid]')).filter(row => !row.closest('.radio-playlist'));
    rows.forEach(function (r) { r.classList.remove('now-playing'); });
    if (!np) return false;
    var matches = np.video_id ? Array.from(rows).filter(r => r.getAttribute('data-vid') === np.video_id) : [];
    var item = np.queue_item;
    if (item && item.playlist && item.playlist === np.playlist_ytm_id) {
      // The native item identifies the planned video even when its counterpart
      // has a different version title. Queue positions can differ from this
      // local snapshot, so use them only to distinguish matching videos.
      var planned = Array.from(rows).filter(r => r.dataset.playlist === item.playlist &&
        r.dataset.vid === item.video_id);
      if (Number.isInteger(item.index)) {
        var slot = planned.filter(r => Number(r.dataset.playlistIndex) === item.index);
        if (slot.length) planned = slot;
      }
      if (planned.length) matches = planned;
    }
    // YouTube can play another video of the requested song. Prefer its exact
    // video ID, then require both title and artist rather than losing the row.
    // Keep version qualifiers so a live recording cannot select a studio row.
    if (!matches.length && np.title && np.artist) {
      var nt = norm(np.title);
      rows.forEach(function (r) {
        if (r.classList.contains('track-variant-unavailable')) return;
        if (nt && norm(r.getAttribute('data-title')) === nt &&
            norm(r.getAttribute('data-artist')) === norm(np.artist)) matches.push(r);
      });
    }
    matches.forEach(r => r.classList.add('now-playing'));
    return matches.length > 0;
  }

  function refreshCells() {
    if (!readsActive) return;
    var plId = (location.pathname.match(/^\/playlist\/(\d+)/) || [])[1];
    var table = document.querySelector('tr[data-vid]')?.closest('table');
    if (table !== metadataTable) {
      metadataRequest?.abort(); metadataRequest = null;
      metadataRevision++;
      metadataTable = table; metaDone = false;
    }
    if (!plId || !table || metaDone || metadataRequest) return;
    var revision = metadataRevision;
    var request = metadataRequest = new AbortController();
    fetch('/playlist/' + plId + '/cells', {signal: request.signal}).then(function (r) {
      if (!r.ok) throw new Error('Metadata read unavailable');
      return r.json();
    }).then(function (d) {
      if (request.signal.aborted || metadataRequest !== request || revision !== metadataRevision ||
          metadataTable !== table || !table.isConnected ||
          (location.pathname.match(/^\/playlist\/(\d+)/) || [])[1] !== plId) return;
      let filled = false;
      (d.cells || []).forEach(function (c) {
        var row = rowByVid(c.video_id); if (!row) return;
        if (c.genre) {
          var g = row.querySelector('.genre-display-wrap');
          if (g && !g.querySelector('.gtag')) {
            var hint = g.querySelector('.ghint');
            if (hint) { hint.replaceWith(window.tcGenreBadge(c.genre)); filled = true; }
            row.setAttribute('data-genre', String(c.genre).toLowerCase());
          }
        }
        if (c.year) {
          var y = row.querySelector('.ydisplay');
          if (y && y.querySelector('.ghint')) { y.textContent = c.year; row.setAttribute('data-year', String(c.year)); filled = true; }
        }
      });
      var facets = document.getElementById('fb-facets-' + plId);
      if (facets && d.feedback_version && facets.dataset.metadataVersion !== d.feedback_version) {
        document.body.dispatchEvent(new CustomEvent('playlist-metadata-changed'));
        filled = true;
      }
      if (d.pending === 0) {
        metaDone = true;
        unchangedCells = 0;
      } else if (!filled && d.feedback_version && d.feedback_version === lastCellsFeedbackVersion) {
        unchangedCells += 1;
      } else {
        unchangedCells = 0;
      }
      if (d.feedback_version) lastCellsFeedbackVersion = d.feedback_version;
      syncTimers();
    }).catch(function () {}).finally(function () {
      if (metadataRequest !== request) return;
      metadataRequest = null;
      // Additions during this read share one follow-up for the current row set.
      // A failed read of that same row set retries on the normal polling interval.
      if (revision !== metadataRevision) refreshCells();
    });
  }

  function highlightCurrent() {
    var current = window.playbackController?.state();
    var actual = window.playbackStatus?.snapshot;
    actual = actual?.connected ? actual.now_playing : null;
    // Highlighting is presentation of the actual song. The app queue entry
    // only picks among duplicate rows while YouTube still plays that video;
    // YouTube's own queue can move on without the app adopting the change.
    if (current && current.entry.source === 'youtube' && actual?.video_id &&
        actual.video_id !== current.entry.videoId) current = null;
    if (current) {
      var rows = Array.from(document.querySelectorAll('tr[data-vid]')).filter(row => !row.closest('.radio-playlist'));
      rows.forEach(row => row.classList.remove('now-playing'));
      var entry = current.entry;
      var matches = entry.occurrenceId ? rows.filter(row =>
        row.dataset.occurrence === String(entry.occurrenceId)) : [];
      // Versions lists individual uploads of one recording. Prefer the exact
      // upload here, keeping playlist occurrences and album matches unchanged.
      if (!matches.length && entry.videoId && document.getElementById('track-variants')) {
        matches = rows.filter(row => row.dataset.vid === entry.videoId && row.classList.contains('track-variant-row'));
      }
      if (!matches.length && entry.recordingId) matches = rows.filter(row =>
        row.dataset.recordingId === String(entry.recordingId) &&
        !row.classList.contains('track-variant-unavailable'));
      if (!matches.length && entry.videoId) matches = rows.filter(row => row.dataset.vid === entry.videoId);
      matches.forEach(row => row.classList.add('now-playing'));
      return;
    }
    var data = window.playbackStatus.snapshot;
    highlight(data?.connected ? data.now_playing : null);
  }
  async function refreshPlays() {
    if (!readsActive || playsRequest || document.hidden) return;
    var rows = [...document.querySelectorAll('tr[data-vid]:has(.track-plays)')];
    var recordings = [...new Set(rows.map(row => Number(row.dataset.recordingId)).filter(id => id > 0))];
    var videos = [...new Set(rows.filter(row => !row.dataset.recordingId).map(row => row.dataset.vid).filter(Boolean))];
    if (!recordings.length && !videos.length) return;
    var request = playsRequest = new AbortController();
    try {
      var response = await fetch('/album/track-plays', {method: 'POST',
        headers: {'Content-Type': 'application/json'}, body: JSON.stringify({recordings, videos}),
        signal: AbortSignal.any([request.signal, AbortSignal.timeout(6000)])});
      if (!response.ok) {
        playsFailed = true;
        syncTimers();
        return;
      }
      var counts = await response.json();
      request.signal.throwIfAborted();
      if (playsFailed) { playsFailed = false; syncTimers(); }
      rows.forEach(function (row) {
        var count = row.dataset.recordingId ? counts.recordings?.[row.dataset.recordingId] : counts.plays?.[row.dataset.vid];
        if (!row.isConnected || !Number.isInteger(count) || count < 0) return;
        row.dataset.plays = count;
        row.querySelector('.track-plays .track-cell').textContent = count || '';
      });
      var total = document.getElementById('playlist-total-plays');
      if (total) total.textContent = [...document.querySelectorAll('#playlist-track-body tr[data-plays]')]
        .reduce((sum, row) => sum + Number(row.dataset.plays || 0), 0);
    } catch (err) {
      if (err?.name !== 'AbortError') { playsFailed = true; syncTimers(); }
    }
    finally { if (playsRequest === request) playsRequest = null; }
  }
  window.addEventListener('playback-state', function () { highlightCurrent(); syncTimers(); });
  function resumeReads() {
    readsActive = true;
    highlightCurrent();
    if (hasPendingCellHints()) refreshCells();
    else metaDone = true;
    refreshPlays();
    syncTimers();
  }
  window.addEventListener('app-page-changed', resumeReads);
  window.addEventListener('pageshow', function (event) { if (event.persisted) resumeReads(); });
  document.addEventListener('htmx:afterSwap', function (e) {
    var target = e.detail?.target;
    var elt = e.detail?.elt;
    if (target?.matches?.('tr.srow') || elt?.matches?.('tr.srow')) return;
    if (target?.closest?.('.tile-suggest') || elt?.closest?.('.tile-suggest')) return;
    if (target?.closest?.('.radio-playlist')) return;
    var hasRows = target
      ? Boolean(target.matches?.('tr[data-vid]') ||
          (target.querySelectorAll && Array.from(target.querySelectorAll('tr[data-vid]')).some(r => !r.closest('.radio-playlist'))))
      : Array.from(document.querySelectorAll('tr[data-vid]')).some(r => !r.closest('.radio-playlist'));
    if (!hasRows) return;
    highlightCurrent();
    if (hasPendingCellHints()) { metaDone = false; refreshCells(); }
    refreshPlays();
    syncTimers();
  });
  highlightCurrent();
  if (hasPendingCellHints()) refreshCells();
  else metaDone = true;
  syncTimers();
})();

