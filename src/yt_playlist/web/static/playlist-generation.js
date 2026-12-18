// A missing response can mean that YouTube saved the playlist. Keep that save
// unresolved across reloads; retrying playback must never submit another create.
const generationWindows = new Map();
const generationRequests = new WeakMap();
const generationRestoredCards = new WeakMap();
const generationWaitMs = 90000;
let generationReturnRestored = false;

function generationTuning(node) {
  const restored = generationRestoredCards.get(node);
  if (restored) return restored.tuning;
  if (!node.matches('.gen-card')) return '';
  // Home may rotate the songs on reload. Recovery follows the chosen genre
  // and vibe, so an intentional change can show a different mix in this lane.
  const recipe = JSON.parse(node.querySelector('.gen-card-body')?.dataset.recipe || '{}');
  return JSON.stringify([recipe.genre_request || null, recipe.vibe || null]);
}

function generationReturnKey(id, pathname, tuning) {
  const lane = 'tc-mix-return:' + pathname + '#' + id;
  return tuning ? lane + ':' + tuning : lane;
}

function generationRetainedReturn(node) {
  const tuning = generationTuning(node);
  const retained = JSON.parse(sessionStorage.getItem(generationReturnKey(node.id, location.pathname, tuning)));
  return generationHasTracks(retained) ? retained : null;
}

function generationHasTracks(context) {
  // The removed track-sheet UI could retain an empty selection. It is not a
  // pending save and must never erase a newly assembled card on return.
  return Array.isArray(context?.tracks) && context.tracks.length > 0 &&
    context.tracks.every(track => track && (track.recording_id || track.video_id || track.local_id));
}

function generationRememberReturn(context, focus = false) {
  try {
    const pathname = new URL(context.returnUrl, location.origin).pathname;
    const key = generationReturnKey(context.id, pathname, context.tuning);
    const previous = JSON.parse(sessionStorage.getItem(key));
    // Keep the destination already confirmed for this selection by its save.
    if ((previous?.saved || previous?.playlist_url || previous?.device_url) &&
        !context.saved && !context.playlist_url && !context.device_url &&
        (!context.launchId || previous.launchId === context.launchId) &&
        generationSelectionKey(previous.id, previous.tracks) === generationSelectionKey(context.id, context.tracks)) {
      context = previous;
    }
    sessionStorage.setItem(key, JSON.stringify(context));
    if (focus) sessionStorage.setItem('tc-mix-return', JSON.stringify({
      id: context.id, returnUrl: context.returnUrl, tuning: context.tuning
    }));
  } catch (_) {}
  return context;
}

function generationAdoptRecord(node, key, context, uncertain = false) {
  const existing = generationWindows.get(node.id);
  if (existing && existing.key === key && (!context.launchId || existing.context.launchId === context.launchId)) {
    existing.node = node;
    if (uncertain) existing.uncertain = true;
    return existing;
  }
  if (existing) clearTimeout(existing.receiptTimer);
  const record = {node, key, context, token: crypto.randomUUID(), sent: true, ...(uncertain ? {uncertain: true} : {})};
  generationWindows.set(node.id, record);
  return record;
}

function genReturnToMix(id, context = null, focus = true) {
  if (context && !generationHasTracks(context)) return false;
  if (context && focus) context = generationRememberReturn(context, true);
  const node = document.getElementById(id);
  if (!node) return false;
  if (context) {
    const payload = node.querySelector('.gen-card-body');
    if (payload?.dataset.tracks !== undefined) {
      payload.dataset.tracks = JSON.stringify(context.tracks);
      payload.dataset.name = context.name;
      const title = node.querySelector('.gen-theme');
      if (title) title.textContent = context.title;
      const poster = node.querySelector('.gen-poster');
      if (poster) poster.replaceChildren(...context.tracks.slice(0, 4).map(track => {
        const tile = document.createElement('span'); tile.className = 'gen-poster-cell';
        const source = track.thumbnail || (track.video_id &&
          'https://i.ytimg.com/vi/' + encodeURIComponent(track.video_id) + '/hqdefault.jpg');
        if (source) {
          const image = document.createElement('img'); image.alt = ''; image.referrerPolicy = 'no-referrer';
          image.onerror = () => {
            if (track.video_id && !image.dataset.fallback) {
              image.dataset.fallback = '1';
              image.src = 'https://i.ytimg.com/vi/' + encodeURIComponent(track.video_id) + '/mqdefault.jpg';
            } else { tile.classList.add('no-art'); image.remove(); }
          };
          image.src = source; tile.append(image);
        } else tile.classList.add('no-art');
        return tile;
      }));
      const key = generationKey(node);
      try { sessionStorage.setItem(key, 'uncertain'); } catch (_) {}
      generationRestoredCards.set(node, context);
      const record = generationAdoptRecord(node, key, context, true);
      if (!context.launchId) generationRecover(record);
      else generationFailure(record);
      if (focus) node.scrollIntoView({block: 'center', behavior: 'smooth'});
      return true;
    }
    const list = node.querySelector('.starter-tracks');
    if (!list) return false;
    const rows = Array.from(node.querySelectorAll('.gen-row'));
    const restored = context.tracks.map((track, index) => {
      const existing = rows.find(row => track.recording_id
        ? row.dataset.recordingId === String(track.recording_id) : row.dataset.vid === track.video_id);
      if (existing) rows.splice(rows.indexOf(existing), 1);
      const row = existing || document.createElement('li');
      row.className = 'gen-row' + (list.matches('.starter-tracks') ? ' starter-track' : '');
      Object.assign(row.dataset, {vid:track.video_id || '', localId:track.local_id || '', title:track.title || '',
        artist:track.artist || '', thumb:track.thumbnail || '', recordingId:track.recording_id || ''});
      row.replaceChildren();
      const number = document.createElement('span');
      number.className = list.matches('.starter-tracks') ? 'starter-number' : 'gen-index';
      number.textContent = index + 1;
      const starter = list.matches('.starter-tracks');
      const art = window.trackThumbnail({...track, thumbnail: track.thumbnail || (track.video_id &&
        'https://i.ytimg.com/vi/' + encodeURIComponent(track.video_id) + '/hqdefault.jpg')}, starter ? 'starter-thumb' : 'gen-th');
      const song = document.createElement('a'); song.className = 'gen-title';
      song.textContent = track.title || '';
      if (track.local_id) song.href = '/track/' + encodeURIComponent(track.local_id);
      else {
        song.href = 'https://music.youtube.com/watch?v=' + encodeURIComponent(track.video_id);
        song.target = '_blank'; song.rel = 'noopener';
      }
      const artist = document.createElement('span'); artist.className = 'gen-artist'; artist.textContent = track.artist || '';
      const meta = document.createElement('span'); meta.className = starter ? 'starter-meta' : 'gen-meta'; meta.append(song, artist);
      if (starter) {
        const content = document.createElement('span'); content.className = 'starter-song'; content.append(art, meta);
        row.append(number, content);
      } else row.append(number, art, meta);
      return row;
    });
    list.replaceChildren(...restored);
    try { sessionStorage.setItem(generationKey(node), 'uncertain'); } catch (_) {}
    const poster = node.querySelector('.gen-poster');
    if (poster) poster.replaceChildren(...restored.slice(0, 4).map(row => {
      const tile = document.createElement('span'); tile.className = 'gen-poster-cell';
      tile.append(row.querySelector('img').cloneNode()); return tile;
    }));
    if (payload) payload.dataset.name = context.name;
    const title = node.querySelector('.gen-theme');
    if (title) title.textContent = context.title;
    node.querySelectorAll('.gen-refresh').forEach(button => { button.disabled = true; });
    // These are the attempted choices, not a newly sampled preview. Keep its
    // existing unresolved-create guard and provide direct song playback.
    const record = generationAdoptRecord(node, generationKey(node), context, true);
    if (!context.launchId) generationRecover(record);
    else generationFailure(record);
    generationRestoredCards.set(node, context);
  }
  if (!focus) return true;
  generationReturnRestored = true;
  node.scrollIntoView({block: 'center', behavior: 'smooth'});
  window.focus();
  return true;
}

function generationClearNodeStorage(node) {
  if (!node?.id) return;
  try {
    const prefix = 'tc-generation:' + node.id + ':';
    const lane = 'tc-mix-return:' + location.pathname + '#' + node.id;
    for (const key of Object.keys(sessionStorage)) {
      if (key.startsWith(prefix) || key === lane || key.startsWith(lane + ':')) sessionStorage.removeItem(key);
    }
    const target = JSON.parse(sessionStorage.getItem('tc-mix-return'));
    if (target?.id === node.id && new URL(target.returnUrl, location.origin).pathname === location.pathname) {
      sessionStorage.removeItem('tc-mix-return');
    }
  } catch (_) {}
}

function generationEnableControls(node) {
  if (!node?.isConnected) return;
  const hasTracks = !!node.querySelector('.gen-play, [hx-post="/home/generate"]');
  node.querySelectorAll('[hx-post="/home/generate"], .gen-refresh, .gen-rm').forEach(button => {
    button.disabled = false;
  });
  if (hasTracks) {
    node.querySelectorAll('.gen-poster').forEach(button => { button.disabled = false; });
  }
}

function generationRestoreReturn() {
  try {
    let target = JSON.parse(sessionStorage.getItem('tc-mix-return'));
    if (target && new URL(target.returnUrl, location.origin).pathname !== location.pathname) target = null;
    if (target?.tracks) {
      if (target.saved || target.playlist_url || target.device_url) {
        sessionStorage.removeItem('tc-mix-return');
        target = null;
      } else if (target.explicitReturn) genReturnToMix(target.id, target);
      else generationRememberReturn(target, true);
    }
    document.querySelectorAll('.gen-card[id], .starter-mix[id], .artist-first-set[id], .rt-draft[id]').forEach(node => {
      if (generationRestoredCards.has(node)) return;
      const context = generationRetainedReturn(node);
      if (!context) return;
      // An already-saved mix completed its navigation; returning to Home must
      // clear its stale marker instead of locking the card disabled.
      if (context.saved || context.playlist_url || context.device_url) {
        generationClearNodeStorage(node);
        generationEnableControls(node);
        return;
      }
      genReturnToMix(node.id, context, !generationReturnRestored && target?.id === node.id
        && (target.tuning || '') === (context.tuning || ''));
    });
  } catch (_) {}
}
document.addEventListener('alpine:initialized', generationRestoreReturn);
// SPA swaps settle before Alpine initializes the new board's focus scope.
document.addEventListener('htmx:afterSettle', () => Alpine.nextTick(generationRestoreReturn));
// Browser Back (bfcache) can restore a Home snapshot whose Play button was
// disabled by hx-disabled-elt="this" right before window.location.assign().
window.addEventListener('pageshow', event => {
  if (!event.persisted) return;
  document.querySelectorAll('.gen-card[id], .starter-mix[id], .artist-first-set[id], .rt-draft[id]').forEach(node => {
    const active = generationWindows.get(node.id);
    if (active?.navigating) {
      genComplete(active.token);
      return;
    }
    if (!node.dataset.generationPending) generationEnableControls(node);
  });
  generationRestoreReturn();
  generationRestoreUnresolved();
});

function generationContext(node) {
  const payload = node.querySelector('.gen-card-body');
  return {id: node.id, name: payload?.dataset.name || '', tuning: generationTuning(node),
    title: node.querySelector('.gen-theme')?.textContent.trim() || payload?.dataset.name || 'Your Mix Tape',
    returnUrl: location.origin + location.pathname + location.search + '#' + node.id,
    tracks: payload?.dataset.tracks !== undefined ? JSON.parse(payload.dataset.tracks) :
      Array.from(node.querySelectorAll('.gen-row, .rt-row'), row => ({
      video_id: row.dataset.vid, title: row.dataset.title, artist: row.dataset.artist,
      thumbnail: row.dataset.thumb, recording_id: row.dataset.recordingId || undefined,
      local_id: row.dataset.localId || undefined
    }))};
}

function generationKey(node) {
  const payload = node.querySelector('.gen-card-body');
  if (payload?.dataset.tracks !== undefined)
    return generationSelectionKey(node.id, JSON.parse(payload.dataset.tracks));
  const tracks = Array.from(node.querySelectorAll('[data-vid]'), row => ({
    video_id: row.dataset.vid, recording_id: row.dataset.recordingId
  }));
  return generationSelectionKey(node.id, tracks);
}

function generationSelectionKey(id, tracks) {
  const identities = tracks.map(track => track.recording_id ? 'recording:' + track.recording_id : track.video_id);
  return 'tc-generation:' + id + ':' + JSON.stringify(identities.sort());
}

function generationUnresolved(node, key) {
  if (sessionStorage.getItem(key)) return true;
  // Earlier saves used video IDs, and some preserved playlist order in the key.
  const prefix = 'tc-generation:' + node.id + ':';
  const videos = Array.from(node.querySelectorAll('[data-vid]'), row => row.dataset.vid).sort();
  const videoKey = prefix + JSON.stringify(videos);
  for (let index = 0; index < sessionStorage.length; index++) {
    const previous = sessionStorage.key(index);
    if (!previous?.startsWith(prefix)) continue;
    try {
      const videos = JSON.parse(previous.slice(prefix.length));
      if (Array.isArray(videos) && videos.length) {
        const previousKey = prefix + JSON.stringify(videos.sort());
        if (previousKey === key || previousKey === videoKey) return true;
      }
    } catch (_) {}
  }
  return false;
}

function generationCard(element) {
  return element.closest('.gen-card, .starter-mix, .artist-first-set, .rt-draft');
}

function generationRestoreUnresolved() {
  document.querySelectorAll('[hx-post="/home/generate"]').forEach(button => {
    const node = generationCard(button);
    if (!node) return;
    const key = generationKey(node);
    let unresolved = false;
    try { unresolved = generationUnresolved(node, key); } catch (_) {}
    if (!unresolved) return;
    const existing = generationWindows.get(node.id);
    if (existing?.node === node && existing.key === key && (existing.uncertain || node.dataset.generationPending)) return;
    let context = generationContext(node);
    try {
      const retained = generationRetainedReturn(node);
      if (retained && generationSelectionKey(retained.id, retained.tracks) === key) context = retained;
    } catch (_) {}
    const record = generationAdoptRecord(node, key, context);
    // A marker with no launch has no server save to look up: it is stale.
    if (!record.context.launchId) { generationRecover(record); return; }
    generationFailure(record);
  });
}
document.addEventListener('alpine:initialized', generationRestoreUnresolved);
document.addEventListener('htmx:afterSwap', generationRestoreUnresolved);
document.addEventListener('htmx:afterSettle', generationRestoreUnresolved);

function generationSettled(node) {
  if (!node.hasAttribute('data-generation-pending')) return;
  delete node.dataset.generationPending;
  // Let the save handler finish updating its card before Home swaps the board.
  queueMicrotask(() => node.dispatchEvent(new Event('mix-save-settled', {bubbles: true})));
}

function generationNote(node) {
  let note = node.querySelector('[data-generation-error]');
  if (note) return note;
  note = document.createElement('div');
  note.className = 'mix-save-status';
  note.dataset.generationError = '';
  note.setAttribute('role', 'status');
  const songs = node.querySelector('.gen-recovery-tracks');
  if (songs) songs.before(note);
  else node.append(note);
  return note;
}

function generationOwnsCard(record) {
  return record.node.isConnected && (!record.key || generationKey(record.node) === record.key);
}

function generationFailure(record) {
  record.uncertain = true;
  clearTimeout(record.timer);
  generationCloseWindow(record);
  // A late failure belongs to the attempted selection even if the card has changed.
  if (generationOwnsCard(record)) {
    generationSettled(record.node);
    if (record.context.saved || record.context.playlist_url || record.context.device_url) {
      generationRecover(record);
      return;
    }
    if (record.context.launchId) record.context = generationRememberReturn(record.context);
    record.node.querySelector('[data-generation-error]')?.remove();
    record.node.querySelectorAll('[hx-post="/home/generate"], .gen-poster, .gen-refresh, .gen-rm').forEach(button => {
      button.disabled = true;
    });
    if (record.context.launchId) {
      if (!record.checkedReceipt && !record.receiptTimer) generationCheckReceipt(record);
      return;
    }
    generationRecover(record);
  }
}

// Clear every unresolved-save marker for a card whose save never reached the
// server, and make its controls usable again.
function generationRecover(record) {
  clearTimeout(record.receiptTimer);
  record.receiptTimer = null;
  const node = record.node;
  genComplete(record.token);
  generationClearNodeStorage(node);
  generationRestoredCards.delete(node);
  node.querySelector('[data-generation-error]')?.remove();
  generationEnableControls(node);
}

async function generationCheckReceipt(record) {
  clearTimeout(record.receiptTimer);
  record.receiptTimer = null;
  if (record.checkingReceipt || !generationOwnsCard(record) || generationWindows.get(record.node.id) !== record) return;
  record.checkedReceipt = record.checkingReceipt = true;
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), 10000);
  let retryableError = false;
  try {
    const response = await fetch('/home/generate/reconcile', {method: 'POST', signal: controller.signal,
      body: new URLSearchParams({launch_id: record.context.launchId})});
    if (!response.ok) {
      retryableError = true;
      return;
    }
    const receipt = await response.json();
    if (receipt === null && generationOwnsCard(record) && !record.context.saved &&
        !record.context.playlist_url && !record.context.device_url) {
      // The server has no save for this launch, so nothing was written: the
      // marker is stale. Free the card instead of leaving it disabled.
      generationRecover(record);
      return;
    }
    if (!receipt || !generationOwnsCard(record)) return;
    if (receipt.saved) Object.assign(record.context, {saved: receipt.saved, added: receipt.added});
    if (receipt.device_url) Object.assign(record.context, {device_url: receipt.device_url, added: receipt.added});
    if (receipt.playlist_url) Object.assign(record.context, {playlist_url: receipt.playlist_url, added: receipt.added});
    generationRememberReturn(record.context);
    if (receipt.pending) {
      record.waitingSave = true;
      record.saveDeadline ||= Date.now() + 30000;
      return;
    }
    record.waitingSave = false;
    if (receipt.playlist_url) {
      if (record.token === record.context.launchId && (receipt.playback_url || receipt.entries)) {
        generationOpenPlaylist(record, receipt);
      } else {
        document.dispatchEvent(new CustomEvent('generated-playlist-saved', {detail: {launch_id: record.token}}));
        window.location.assign(receipt.playlist_url);
      }
    } else {
      generationRecover(record);
    }
  } catch (error) {
    retryableError = true;
    console.debug('saved mix receipt check deferred', error);
  } finally {
    clearTimeout(timer);
    record.checkingReceipt = false;
    if (retryableError && generationOwnsCard(record) && generationWindows.get(record.node.id) === record) {
      record.reconcileErrors = (record.reconcileErrors || 0) + 1;
      if (record.reconcileErrors < 3) {
        record.checkedReceipt = false;
        clearTimeout(record.receiptTimer);
        record.receiptTimer = setTimeout(() => {
          record.receiptTimer = null;
          generationCheckReceipt(record);
        }, 1000 * record.reconcileErrors);
      } else {
        // Never trap the Mix Tape play button disabled indefinitely when
        // receipt reconciliation cannot reach the server.
        generationRecover(record);
      }
      return;
    }
    if (record.waitingSave && generationOwnsCard(record) && generationWindows.get(record.node.id) === record) {
      if (Date.now() < record.saveDeadline) {
        clearTimeout(record.receiptTimer);
        record.receiptTimer = setTimeout(() => {
          record.receiptTimer = null;
          generationCheckReceipt(record);
        }, 700);
      } else {
        const destination = record.context.playlist_url;
        generationRecover(record);
        if (destination) window.location.assign(destination);
      }
    }
  }
}

function generationCloseWindow(record) {
  try { if (record.tab && !record.tab.closed) record.tab.close(); } catch (_) {}
  if (record.popupUrl) URL.revokeObjectURL(record.popupUrl);
}

// The transition window belongs to this save. It never contains a playlist UI.
function genOpenYT(id) {
  const node = document.getElementById(id);
  const key = generationKey(node);
  const existing = generationWindows.get(id);
  if (existing?.sent && existing.key === key) {
    existing.node = node;
    generationFailure(existing);
    return;
  }
  let unresolved = false;
  try { unresolved = generationUnresolved(node, key); } catch (_) {}
  const record = {node, key, context: generationContext(node), token: crypto.randomUUID(), sent: unresolved, uncertain: unresolved};
  if (!unresolved && node.matches('.gen-card')) record.context.launchId = record.token;
  generationWindows.set(id, record);
  if (unresolved) { generationFailure(record); return; }
  try {
    const tab = record.tab = window.open('', '_blank');
    if (!tab) return;
    const template = document.getElementById('mix-launch-loader');
    if (!template) { tab.close(); return; }
    const context = JSON.stringify(record.context).replace(/</g, '\\u003c');
    const script = `const deadline = setTimeout(() => window.close(), ${generationWaitMs});
    document.addEventListener('DOMContentLoaded', () => {
      const mix = ${context};
      const loader = window.createLaunchLoader?.(document.querySelector('.gen-loader'), {
        thumbs: mix.tracks.map(track => track.thumbnail ||
          (track.video_id ? 'https://i.ytimg.com/vi/' + encodeURIComponent(track.video_id) + '/hqdefault.jpg' : '')),
        statuses: ['Wiring up your playlist', 'Getting your music ready']
      });
      window.addEventListener('pagehide', () => { clearTimeout(deadline); loader?.destroy(); }, {once: true});
    });`;
    record.popupUrl = URL.createObjectURL(new Blob([
      '<!doctype html><html class="gen-page"><head><meta charset="utf-8">',
      '<base href="' + location.origin + '/"><title>Wiring up your playlist…</title>',
      document.querySelector('link[rel="stylesheet"]').outerHTML,
      '<script defer src="/static/theme.js"></script>',
      '<script defer src="/static/generating.js"></script></head><body>',
      template.innerHTML, '<script>' + script + '</script></body></html>'
    ], {type: 'text/html'}));
    tab.location.replace(record.popupUrl);
  } catch (error) { console.debug('Mix transition unavailable', error); }
}

function isGeneratedPlayback(path) {
  return path === '/home/generate' || /^\/road_trip\/draft\/\d+\/save$/.test(path);
}

function generationRequest(elt) {
  return Array.from(generationWindows.values()).find(item => item.node.contains(elt));
}

async function generationOpenPlaylist(record, {entries, playback_url, playlist_url}) {
  if (record.navigating) return;
  record.navigating = true;
  clearTimeout(record.timer);
  // Decide between attaching to the dispatched seed and playing the saved mix
  // only after the seed dispatch has settled, so the first song never replays.
  if (record.seedPromise) await Promise.race([record.seedPromise, new Promise(resolve => setTimeout(resolve, 4000))]);
  document.dispatchEvent(new CustomEvent('generated-playlist-saved', {
    detail: {launch_id: record.token},
  }));
  // Receipt recovery repeats only the playback handoff, never the playlist write.
  if (record.seedStarted) {
    if (!window.playbackController.attachGenerated(record.token, entries)) {
      genComplete(record.token);
      return;
    }
    window.location.assign(playlist_url);
    return;
  }
  const playback = playback_url ? window.tcPlay(playback_url) : window.playbackController.play(entries);
  const started = playback.catch(error => console.debug('Mix playback unavailable', error));
  if (playback_url) started.finally(() => window.location.assign(playlist_url));
  else window.location.assign(playlist_url);
}

// A card whose earlier save is still unresolved reconciles that save instead of
// starting another. This must be decided before any song is dispatched: a seed
// that plays while its save is refused leaves audio with no playlist.
function generationBlocked(elt) {
  const node = generationCard(elt);
  if (!node) return false;
  let unresolved = false;
  try { unresolved = generationUnresolved(node, generationKey(node)); } catch (_) {}
  if (unresolved) generationRestoreUnresolved();
  return unresolved;
}

document.addEventListener('htmx:confirm', async event => {
  const {path, elt, question, issueRequest} = event.detail;
  if (event.defaultPrevented || question || !isGeneratedPlayback(path)) return;
  event.preventDefault();
  if (path === '/home/generate' && generationBlocked(elt)) return;
  const record = generationRequest(elt);
  if (path === '/home/generate' && record && record.context.launchId === record.token && !record.sent) {
    if (record.starting) return;
    record.starting = true;
    // The save is simple CRUD and never waits on playback. Dispatch the first
    // song and issue the save together: the intent ID is made here so the
    // request does not depend on the seed response, on playback state, or on
    // an On Air session ending. A failed or slow seed cannot block the save.
    record.seedPlaybackId = window.playbackController.newIntentId();
    const seed = window.playbackController.startGenerated(
      record.context.tracks, record.token, record.context.name, record.seedPlaybackId)
      .then(started => { record.seedStarted = !!started; return started; })
      .catch(error => {
        console.debug('Mix seed dispatch deferred', error);
        record.seedStarted = false;
        return null;
      });
    record.seedPromise = seed;
    // Give the dispatch a short head start so its playback intent is
    // registered before the save binds the queue; never wait on its result.
    await Promise.race([seed, new Promise(resolve => setTimeout(resolve, 1500))]);
    record.starting = false;
  }
  issueRequest(true);
});

document.addEventListener('htmx:configRequest', event => {
  if (!isGeneratedPlayback(event.detail.path)) return;
  const record = generationRequest(event.detail.elt);
  if (record) {
    event.detail.parameters.launch_id = record.token;
    if (record.seedPlaybackId) event.detail.parameters.seed_playback_id = record.seedPlaybackId;
  }
});

// HTMX delivers this before following HX-Redirect, without replacing the mix.
document.addEventListener('generated-playlist-saved', event => {
  // Keep the spoke loader open while the destination is still loading.
  const complete = () => {
    window.removeEventListener('pagehide', complete);
    window.removeEventListener('app-page-changed', complete);
    genComplete(event.detail.launch_id);
  };
  window.addEventListener('pagehide', complete, {once: true});
  window.addEventListener('app-page-changed', complete, {once: true});
});

document.addEventListener('htmx:beforeRequest', event => {
  if (event.detail.requestConfig?.path !== '/home/generate') return;
  const node = generationCard(event.detail.elt);
  // Check durable unresolved identity independently of click handlers and old
  // DOM ownership. Reconnect can replace the card before its settle callbacks.
  if (node) {
    let unresolved = false;
    try { unresolved = generationUnresolved(node, generationKey(node)); } catch (_) {}
    if (unresolved) {
      event.preventDefault();
      generationRestoreUnresolved();
      return;
    }
  }
  const record = generationRequest(event.detail.elt);
  if (!record) return;
  if (record.sent) { event.preventDefault(); generationFailure(record); return; }
  record.sent = true;
  record.node.querySelector('[data-generation-error]')?.remove();
  record.node.dataset.generationPending = 'true';
  try { sessionStorage.setItem(record.key, record.token); } catch (_) {}
  generationRequests.set(event.detail.xhr, record);
  record.timer = setTimeout(() => generationFailure(record), generationWaitMs);
});

document.addEventListener('htmx:afterRequest', event => {
  const record = generationRequests.get(event.detail.xhr);
  if (!record) return;
  if (event.detail.xhr.getResponseHeader('X-Mix-Playback') === '1') {
    const result = JSON.parse(event.detail.xhr.responseText);
    clearTimeout(record.timer);
    if (generationOwnsCard(record)) {
      // A mix opens in the ordinary playlist table. Dispatch native playlist
      // playback before leaving this document; recording queues persist across
      // app navigation while the shared player resolves their audio sources.
      generationOpenPlaylist(record, result);
    } else {
      genComplete(record.token);
    }
  } else if (event.detail.xhr.getResponseHeader('X-Mix-Rejected') === '1') {
    genComplete(record.token);
    if (generationOwnsCard(record)) generationNote(record.node).textContent = 'No songs were saved. Try another mix.';
  } else if (event.detail.failed || event.detail.xhr.status === 0) {
    clearTimeout(record.timer);
    generationFailure(record);
    // HTMX restores disabled elements after dispatching its lifecycle events.
    // Only re-apply if the record is still active and has not already recovered.
    setTimeout(() => {
      if (generationWindows.get(record.node.id) === record) generationFailure(record);
    }, 0);
  }
});

function genComplete(token, uncertain = false) {
  const record = Array.from(generationWindows.values()).find(item => item.token === token);
  if (record) {
    clearTimeout(record.timer);
    clearTimeout(record.receiptTimer);
    record.receiptTimer = null;
    generationCloseWindow(record);
    generationSettled(record.node);
    if (uncertain) {
      generationRememberReturn(record.context, true);
      generationRestoredCards.set(record.node, record.context);
    } else {
      generationEnableControls(record.node);
      try { sessionStorage.removeItem(record.key); } catch (_) {}
      try {
        const pathname = new URL(record.context.returnUrl, location.origin).pathname;
        const key = generationReturnKey(record.node.id, pathname, record.context.tuning);
        const previous = JSON.parse(sessionStorage.getItem(key));
        if (previous && generationSelectionKey(previous.id, previous.tracks) === record.key) {
          sessionStorage.removeItem(key);
          const target = JSON.parse(sessionStorage.getItem('tc-mix-return'));
          if (target?.returnUrl === record.context.returnUrl && (target.tuning || '') === record.context.tuning) {
            sessionStorage.removeItem('tc-mix-return');
          }
        }
      } catch (_) {}
    }
    if (generationWindows.get(record.node.id) === record) generationWindows.delete(record.node.id);
  }
  return record?.context;
}

