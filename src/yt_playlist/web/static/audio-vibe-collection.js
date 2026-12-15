// Collection belongs to the extension. This document observes it and owns human drafts.
// On Home the module can arrive while the first card is still being parsed.
if (document.readyState === 'loading') {
  await new Promise(resolve => document.addEventListener('DOMContentLoaded', resolve, {once: true}));
}
const version = new URL(import.meta.url).search;
const root = document.querySelector('[data-audio-vibe-collection]');
const ratingRoot = document.querySelector('[data-audio-vibe-banner]');
const RUN = 'tuneconsole.audio-vibes.run.1', VIEW = 'tuneconsole.audio-vibes.view.1';
const CARD_KEY = 'tuneconsole.audio-vibes.cards.1';
const RECENT = 'tuneconsole.audio-vibes.recent.1';
const OUTBOX = 'tuneconsole.audio-vibes.outbox.1';
const TAXONOMY = root?.dataset.taxonomyVersion;
const diagnosticPage = `${Date.now().toString(36)}-${Math.random().toString(36).slice(2)}`;
const diagnostics = new Map();
let run = read(RUN), view = read(VIEW), closed = false, port = null, retryAt = 0;
let connectAttempts = 0, runtimeUnavailable = false;
let receivedAt = Date.now(), signature = null, lastReceipt = null, timer = null;
let recentSignature = JSON.stringify(read(RECENT, []));
let status = {phase: 'connecting', message: 'Connecting to the TuneConsole extension…'};
const connecting = new Map(), requests = new Set(), loading = new Set(), reloads = new Set(), restored = new Set();

function diagnose(event, detail = {}, signature = JSON.stringify(detail), slot = event) {
  if (closed || diagnostics.get(slot) === signature) return;
  diagnostics.set(slot, signature);
  // Best-effort state transitions, never polling receipts, song titles or audio.
  // Keep diagnostic delivery independent of collection and human draft requests.
  try {
    fetch('/audio-vibes/diagnostics', {method: 'POST', keepalive: true,
      headers: {'Content-Type': 'application/json'}, body: JSON.stringify({
        page_id: diagnosticPage, asset_version: new URL(import.meta.url).searchParams.get('v') || '',
        path: location.pathname.slice(0, 256), event, ...detail})}).catch(() => {});
  } catch (error) {}
}

function read(key, fallback = null) {
  try { return JSON.parse(localStorage.getItem(key)) ?? fallback; }
  catch (error) { return fallback; }
}
function write(key, value) {
  try { localStorage.setItem(key, JSON.stringify(value)); return true; }
  catch (error) { console.warn('Browser storage is unavailable. Keep this page open to retain unsaved labels.'); return false; }
}
async function request(url, body) {
  const controller = new AbortController();
  const timeout = setTimeout(() => controller.abort(), 10000);
  requests.add(controller);
  try {
    const response = await fetch(url, {signal: controller.signal,
      headers: {'Accept': 'application/json', ...(body ? {'Content-Type': 'application/json'} : {})},
      ...(body ? {method: 'POST', body: JSON.stringify(body)} : {})});
    if (!response.ok) {
      const error = Error(`Vibe request failed (HTTP ${response.status}).`);
      error.status = response.status;
      throw error;
    }
    const value = await response.json();
    diagnostics.delete('request:' + url.split('?')[0].replace(/\/runs\/[^/]+$/, '/runs/:id'));
    return value;
  } catch (error) {
    if (!closed) diagnose('request_failed', {api_status: error.status || 0,
      detail: `${body ? 'POST' : 'GET'} ${url.split('?')[0]}: ${error.message}`.slice(0, 256)}, String(error.status || 0),
      'request:' + url.split('?')[0].replace(/\/runs\/[^/]+$/, '/runs/:id'));
    throw error;
  } finally { clearTimeout(timeout); requests.delete(controller); }
}
function compatible(value) {
  return value?.taxonomy_version === TAXONOMY && Array.isArray(value.samples);
}
function hasStoredCards() {
  return read(CARD_KEY, []).some(row => !row.dismissed || row.dirty);
}
function hasActiveDiagnostics() {
  return Boolean(run || hasStoredCards() || window.playbackStatus?.snapshot?.connected);
}
let cards = null, cardsPromise = null;
async function ensureCards() {
  if (cards) return cards;
  if (!ratingRoot || closed) return null;
  if (!cardsPromise) {
    cardsPromise = import('./audio-vibe-banner.js' + version)
      .then(({createCards}) => createCards({
        root: ratingRoot, request, read, write, taxonomy: TAXONOMY, diagnose, onChange: () => syncPolling()}))
      .then(instance => { cards = instance; return cards; })
      .catch(error => {
        cardsPromise = null;
        diagnose('cards_failed', {detail: String(error.message).slice(0, 256)});
        return null;
      });
  }
  return cardsPromise;
}
async function observe(playback) {
  const target = cards || await ensureCards();
  return target?.accept({run_id: playback.id,
    playback: {video_id: playback.video_id, title: playback.title, artist: playback.artist},
    samples: [], prediction: null, collection_status: status,
    choices: JSON.parse(ratingRoot.dataset.choices), taxonomy_version: TAXONOMY}, {placeholder: true});
}
function merge(value) {
  if (closed || !compatible(value)) return;
  if (value.run_id === run?.id) value.collection_status = status;
  if (cards) cards.accept(value);
  else ensureCards().then(target => target?.accept(value));
  if (value.run_id !== run?.id) return;
  const previous = view?.run_id === value.run_id ? view : null;
  if (previous && previous.samples.length > value.samples.length)
    value = {...previous, choices: value.choices || previous.choices, feedback: value.feedback || previous.feedback};
  view = value;
  write(VIEW, value);
}
async function loadRun(id, playback = null) {
  if (loading.has(id)) { reloads.add(id); return; }
  loading.add(id);
  try {
    playback ||= run?.id === id ? run : null;
    // Admit playback before starting its GET. Later responses only update that
    // existing occurrence, including when another tab dismisses it meanwhile.
    if (playback) await observe(playback);
    const query = playback ? '?video_id=' + encodeURIComponent(playback.video_id) : '';
    const value = await request('/audio-vibes/runs/' + encodeURIComponent(id) + query);
    value.playback ||= playback;
    merge(value);
    restored.add(id);
  } catch (error) { /* Durable extension metadata and the human card index retry independently. */ }
  finally {
    loading.delete(id);
    if (reloads.delete(id) && !closed) loadRun(id, playback);
  }
}
function changed(value) {
  if (!value?.id) return;
  const next = JSON.stringify([value.id, value.points]);
  run = {...value, collection_status: status};
  write(RUN, run);
  if (next !== signature) { signature = next; loadRun(run.id); }
  observe(run);
  syncPolling();
}

function restore() {
  try { port?.postMessage({type: 'restore', run: read(RUN), samples: read(OUTBOX, [])}); }
  catch (error) { /* No metadata is removed until the extension acknowledges storage. */ }
}
function receive(data) {
  if (data.type === 'restored') {
    const ids = new Set(data.ids);
    write(OUTBOX, read(OUTBOX, []).filter(sample => !ids.has(sample.id)));
  } else if (data.type === 'collection' && data.protocol === 1) {
    status = data.status || null;
    const previousRuns = data.recent || [];
    const recent = new Set([data.run?.id, ...previousRuns.map(previous => previous.id)]);
    const previousChecks = previousRuns.filter(previous => previous.sampling_complete)
      .map(({id, points, sampling_complete}) => ({id, points, sampling_complete}));
    const next = JSON.stringify(previousChecks);
    const refresh = recentSignature !== next && write(RECENT, previousChecks);
    if (refresh) recentSignature = next;
    for (const id of restored) if (!recent.has(id)) restored.delete(id);
    if (data.run) changed(data.run);
    for (const previous of previousRuns) if (!restored.has(previous.id)) loadRun(previous.id, previous);
    if (refresh) {
      if (cards) cards.render();
      else if (read(RECENT, []).length) ensureCards().then(target => target?.render());
    }
    if (data.receipt && data.receipt.id !== lastReceipt) {
      lastReceipt = data.receipt.id;
      loadRun(data.receipt.run_id);
    }
    syncPolling();
  }
}
function disconnect(candidate) {
  clearTimeout(connecting.get(candidate));
  connecting.delete(candidate);
  // A local Port.disconnect() only notifies the other end. Always settle our
  // own attempt here, including timeout, rejection and competing candidates.
  try { candidate.disconnect(); } catch (error) {}
}
function unavailable() {
  if (closed || port || connecting.size) return;
  if (!status?.update) status = {phase: 'unavailable',
    message: 'Reload the TuneConsole extension, then reload this page to resume audio checks.'};
  if (hasActiveDiagnostics()) {
    diagnose('extension_unavailable', {reason: status.update ? 'update_required' : 'disconnected'});
    playbackHint();
  }
  if (run) changed(run);
}
function connect() {
  if (closed || !root || port || connecting.size || runtimeUnavailable || Date.now() < retryAt) return;
  if (!globalThis.chrome?.runtime?.connect) {
    runtimeUnavailable = true;
    status = {phase: 'unavailable', message: 'Reload the TuneConsole extension, then reload this page in Chrome or Chromium.'};
    if (hasActiveDiagnostics()) diagnose('extension_unavailable', {reason: 'runtime_unavailable'});
    if (run) changed(run);
    syncPolling();
    return;
  }
  retryAt = Date.now() + Math.min(60000, 2000 * 2 ** Math.min(connectAttempts++, 5));
  for (const id of root.dataset.extensionIds.split(',').filter(Boolean)) {
    try {
      const candidate = chrome.runtime.connect(id, {name: 'tc-audio-collection'});
      connecting.set(candidate, setTimeout(() => { disconnect(candidate); unavailable(); }, 3000));
      candidate.onMessage.addListener(data => {
        if (closed || (!connecting.has(candidate) && candidate !== port)) return;
        if (data?.type === 'ready' && data.protocol === 1 && !port) {
          clearTimeout(connecting.get(candidate));
          port = candidate;
          connectAttempts = 0;
          retryAt = 0;
          connecting.delete(candidate);
          for (const other of connecting.keys()) disconnect(other);
          status = null;
          root.dataset.extensionVersion = data.extension_version || 'unknown';
          root.dataset.collectionProtocol = String(data.protocol);
          if (run) changed(run);
          restore();
          syncPolling();
        } else if (data?.type === 'ready' && data.protocol !== 1) {
          status = {phase: 'unavailable', update: true,
            message: 'Update to TuneConsole extension 0.1.24 or later, then reload this page to resume audio checks.'};
          root.dataset.extensionVersion = data.extension_version || 'unknown';
          root.dataset.collectionProtocol = String(data.protocol ?? 'legacy');
          diagnose('extension_legacy', {extension_id: id,
            extension_version: root.dataset.extensionVersion, protocol: root.dataset.collectionProtocol});
          disconnect(candidate);
          if (run) changed(run);
          playbackHint();
          unavailable();
          syncPolling();
        }
        else if (candidate === port) receive(data);
      });
      candidate.onDisconnect.addListener(() => {
        void chrome.runtime.lastError;
        clearTimeout(connecting.get(candidate));
        connecting.delete(candidate);
        if (port === candidate) port = null;
        unavailable();
        syncPolling();
      });
    } catch (error) {}
  }
  unavailable();
}
function playbackHint() {
  const data = window.playbackStatus?.audioSnapshot ?? window.playbackStatus?.snapshot;
  const playing = data?.connected && data.now_playing;
  const reason = port ? 'extension_owned' : status?.phase !== 'unavailable' ? 'connecting'
    : window.tvPlaybackControls?.active() ? 'tv_playback' : !data ? 'no_status'
    : !data.connected ? 'disconnected' : !playing?.video_id ? 'no_track'
    : playing.paused !== false ? 'paused' : (playing.snapshot_age || 0) > 6 ? 'stale' : 'observed';
  const sig = reason === 'extension_owned'
    ? JSON.stringify([reason])
    : JSON.stringify([reason, playing?.video_id]);
  diagnose('playback', {reason, ...(playing ? {
    video_id: playing.video_id, paused: playing.paused,
    snapshot_age: Math.min(86400, Math.max(0, playing.snapshot_age || 0))} : {}),
    ...(data ? {connected: data.connected} : {})}, sig);
  if (reason !== 'observed') return;
  // Labels may be entered before the extension reconnects. Its restore handshake
  // adopts this occurrence only when it does not already own one.
  const replay = run?.video_id === playing.video_id && playing.position < 5
    && run.last_position > Math.max(30, (playing.duration || Infinity) * .8);
  if (run?.video_id !== playing.video_id || replay || receivedAt - run.updated_at > 86400000)
    changed({id: crypto.randomUUID(), ...playing,
    points: {}, attempts: {}, retry_after: {}, last_position: playing.position, updated_at: receivedAt});
  else if (run.updated_at !== receivedAt) {
    run.last_position = playing.position;
    run.updated_at = receivedAt;
    write(RUN, run);
  }
}
function tick() {
  if (document.hidden && !port && !run) return;
  connect(); playbackHint();
  if (!document.hidden) cards?.tick();
  if (port && read(OUTBOX, []).length) restore();
  if (run && !restored.has(run.id)) loadRun(run.id);
  syncPolling();
}
window.addEventListener('bridge-status', () => { receivedAt = Date.now(); playbackHint(); syncPolling(); });
window.addEventListener('app-before-auto-reload', event => { if (cards?.interacting()) event.preventDefault(); });
window.addEventListener('storage', event => {
  if (event.key === RUN && !port) { const value = read(RUN); if (value) changed(value); }
  if (event.key === VIEW) { const value = read(VIEW); if (value) merge(value); }
  if (event.key === RECENT) {
    if (cards) cards.render();
    else if (read(RECENT, []).length) ensureCards().then(target => target?.render());
  }
  syncPolling();
});
function hasActiveVibeWork() {
  return (root && !port && !runtimeUnavailable && (
      Boolean(window.playbackStatus?.snapshot?.connected) ||
      Boolean(run) ||
      Boolean(cards?.hasPendingWork?.()) ||
      read(OUTBOX, []).length > 0)) ||
    Boolean(run && !restored.has(run.id)) ||
    Boolean(port && read(OUTBOX, []).length > 0) ||
    Boolean(cards?.hasPendingWork?.());
}
function syncPolling() {
  if (!closed && !document.hidden && hasActiveVibeWork()) {
    if (timer === null) timer = setInterval(tick, 2000);
  } else if (timer !== null) {
    clearInterval(timer); timer = null;
  }
}
document.addEventListener('visibilitychange', () => {
  if (!document.hidden && !port && !runtimeUnavailable) {
    retryAt = 0; connectAttempts = 0;
  }
  syncPolling();
  if (!document.hidden && !closed && hasActiveVibeWork()) tick();
});
document.addEventListener('htmx:afterSwap', () => { syncPolling(); });
window.addEventListener('pagehide', () => {
  closed = true; if (timer !== null) { clearInterval(timer); timer = null; }
  if (cards) cards.stopped = true;
  for (const controller of requests) controller.abort();
  port?.disconnect(); port = null;
  for (const candidate of connecting.keys()) disconnect(candidate);
});
window.addEventListener('pageshow', event => {
  if (!event.persisted) return;
  closed = false;
  if (cards) cards.stopped = false;
  syncPolling();
  if (hasActiveVibeWork()) tick();
});
if (view?.run_id !== run?.id || !compatible(view)) view = null;
if (ratingRoot && (run || hasStoredCards() || read(RECENT, []).length > 0)) ensureCards();
if (run) changed(run);
if (root && globalThis.chrome?.runtime?.connect) connect();
syncPolling();
if (hasActiveVibeWork()) tick();
