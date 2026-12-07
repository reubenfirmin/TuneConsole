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
  var cellsTimer = null, playsTimer = null;
  function stopTimers() {
    if (cellsTimer !== null) { clearInterval(cellsTimer); cellsTimer = null; }
    if (playsTimer !== null) { clearInterval(playsTimer); playsTimer = null; }
  }
  function syncTimers() {
    if (!readsActive || document.hidden) { stopTimers(); return; }
    var hasPlaylist = /^\/playlist\/(\d+)/.test(location.pathname) && !!document.querySelector('tr[data-vid]');
    if (hasPlaylist && !metaDone) {
      if (cellsTimer === null) cellsTimer = setInterval(refreshCells, 2500);
    } else if (cellsTimer !== null) {
      clearInterval(cellsTimer); cellsTimer = null;
    }
    var hasPlays = !!document.querySelector('tr[data-vid]:has(.track-plays)');
    if (hasPlays) {
      if (playsTimer === null) playsTimer = setInterval(refreshPlays, 2500);
    } else if (playsTimer !== null) {
      clearInterval(playsTimer); playsTimer = null;
    }
  }
  function cancelReads() {
    readsActive = false;
    stopTimers();
    metadataRevision++; metaDone = false;
    metadataRequest?.abort(); metadataRequest = null;
    playsRequest?.abort(); playsRequest = null;
  }
  window.addEventListener('app-page-leaving', cancelReads);
  window.addEventListener('pagehide', cancelReads);
  document.addEventListener('playlist-track-added', function () {
    metadataRevision++;
    metaDone = false;
    refreshCells();
    highlightCurrent();
  });
  window.addEventListener('song-metadata-updated', function () {
    document.body.dispatchEvent(new CustomEvent('playlist-metadata-changed'));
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
      (d.cells || []).forEach(function (c) {
        var row = rowByVid(c.video_id); if (!row) return;
        if (c.genre) {
          var g = row.querySelector('.genre-display-wrap');
          if (g && !g.querySelector('.gtag')) {
            var hint = g.querySelector('.ghint');
            if (hint) hint.replaceWith(window.tcGenreBadge(c.genre));
            row.setAttribute('data-genre', String(c.genre).toLowerCase());
          }
        }
        if (c.year) {
          var y = row.querySelector('.ydisplay');
          if (y && y.querySelector('.ghint')) { y.textContent = c.year; row.setAttribute('data-year', String(c.year)); }
        }
      });
      var facets = document.getElementById('fb-facets-' + plId);
      if (facets && d.feedback_version && facets.dataset.metadataVersion !== d.feedback_version) {
        document.body.dispatchEvent(new CustomEvent('playlist-metadata-changed'));
      }
      if (d.pending === 0) { metaDone = true; syncTimers(); }   // everything resolved: stop refreshing cells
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
      if (!matches.length && entry.recordingId) matches = rows.filter(row =>
        row.dataset.recordingId === String(entry.recordingId));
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
      if (!response.ok) return;
      var counts = await response.json();
      request.signal.throwIfAborted();
      rows.forEach(function (row) {
        var count = row.dataset.recordingId ? counts.recordings?.[row.dataset.recordingId] : counts.plays?.[row.dataset.vid];
        if (!row.isConnected || !Number.isInteger(count) || count < 0) return;
        row.dataset.plays = count;
        row.querySelector('.track-plays .track-cell').textContent = count || '';
      });
      var total = document.getElementById('playlist-total-plays');
      if (total) total.textContent = [...document.querySelectorAll('#playlist-track-body tr[data-plays]')]
        .reduce((sum, row) => sum + Number(row.dataset.plays || 0), 0);
    } catch (_) { /* Keep the last confirmed counts during a connection failure. */ }
    finally { if (playsRequest === request) playsRequest = null; }
  }
  window.addEventListener('bridge-status', highlightCurrent);
  window.addEventListener('playback-state', highlightCurrent);
  function resumeReads() {
    readsActive = true;
    highlightCurrent(); refreshCells(); refreshPlays(); syncTimers();
  }
  window.addEventListener('app-page-changed', resumeReads);
  window.addEventListener('pageshow', resumeReads);
  document.addEventListener('visibilitychange', function () {
    if (document.hidden) stopTimers();
    else if (readsActive) { refreshCells(); refreshPlays(); syncTimers(); }
  });
  document.addEventListener('htmx:afterSwap', function () { highlightCurrent(); refreshCells(); refreshPlays(); syncTimers(); });
  document.addEventListener('DOMContentLoaded', function () { highlightCurrent(); refreshCells(); syncTimers(); }, {once: true});
  highlightCurrent();
  refreshCells();
  refreshPlays();
  syncTimers();
})();

