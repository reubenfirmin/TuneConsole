// The app sends desired queue state once, without a completion handshake.
// This extension owner retains it and privately verifies/retries native work;
// no queue result or snapshot is sent back to drive application decisions.
function createRadioSession({pickTab, warn, report = () => false, hasPendingPlaylist = () => false}) {
  const RETRY_DELAYS_MS = [400, 600, 1000, 1500, 3000, 3000, 5000];
  let lastReport = '';
  let forceRefreshAll = false;
  const forceRefreshPlaylists = new Set();
  let forceRefreshGeneration = 0;
  let lastAttemptedForceGeneration = 0;
  const intent = createRetainedIntent({
    key: 'radio-intent', apply, warn, lifetimeMs: 15 * 60 * 1000,
    retryMs: attempt => RETRY_DELAYS_MS[Math.min(attempt, RETRY_DELAYS_MS.length - 1)],
  });

  async function apply(frame, {current, checkpoint, state}) {
    let result;
    const playlist = frame.playlist || '';
    const currentForceGen = forceRefreshGeneration;
    const forceRefresh = forceRefreshAll || (!!playlist && forceRefreshPlaylists.has(playlist));
    if (forceRefresh) lastAttemptedForceGeneration = Math.max(lastAttemptedForceGeneration, currentForceGen);
    const deferRefresh = !forceRefresh && !!frame.refresh && hasPendingPlaylist(playlist);
    const enforceNext = state?.enforceRetired ? null : (frame.enforceNext ?? null);
    try {
      const tab = await pickTab();
      if (!tab) throw Error("No YouTube Music tab is open.");
      if (!current()) return {ok: false};
      await chrome.scripting.executeScript({
        target: {tabId: tab.id}, world: "MAIN", files: ["radio_session.js"],
      });
      if (!current()) return {ok: false};
      const results = await chrome.scripting.executeScript({
        target: {tabId: tab.id}, world: "MAIN",
        // A navigation between injections leaves a new document. Returning
        // no result lets the retained command install the observer again.
        func: frame => window.__tcRadioSession?.update(frame),
        args: [{playlist: frame.playlist, videoIds: frame.videoIds,
          videoIdGroups: frame.videoIdGroups ?? null,
          refresh: !!frame.refresh && !deferRefresh, forceRefresh,
          advanceFrom: frame.advanceFrom ?? null,
          seedPlayback: frame.seedPlayback ?? null,
          enforceNext}],
      });
      result = results[0]?.result || {ok: false, error: "The playlist observer returned no result."};
      if (forceRefresh && current() && forceRefreshGeneration === currentForceGen &&
          (result.refresh === 'requested' || result.playback_synced === true || !frame.refresh)) {
        forceRefreshAll = false;
        if (playlist) forceRefreshPlaylists.delete(playlist);
      }
      if (enforceNext && result.enforce?.status === 'confirmed' && current()) {
        await checkpoint({enforceRetired: true});
      }
    } catch (error) {
      result = {ok: false, error: String(error?.message || error)};
    }
    // This result remains between the MAIN companion and its worker. Only the
    // explicit YouTube/local handoff elsewhere may coordinate with the app.
    // The log-only report below is a diagnostic for the application log; the
    // app never reads it to decide, retry, complete or acknowledge anything.
    const native = result.native || {};
    const view = {observerVersion: result.observerVersion ?? null, nativeAvailable: native.available === true,
      selectedVideo: String(native.selectedItem?.videoId ?? '').slice(0, 16),
      nativeSongs: native.videoIds?.length ?? null, nativePlaylists: (native.playlistIds || []).join(',').slice(0, 120),
      nativeIndex: native.selectedIndex ?? null, playerPlaylist: String(result.player?.playlist_ytm_id ?? '').slice(0, 64),
      playerVideo: String(result.player?.video_id ?? '').slice(0, 16), attempts: result.refreshRequest?.attempts ?? null,
      endpoint: String(result.endpointState ?? '').slice(0, 32),
      mismatch: String(result.mismatch ?? '').slice(0, 120),
      enforce: String(result.enforce?.status ?? '').slice(0, 32),
      refreshError: String(result.refreshRequest?.error ?? '').slice(0, 200)};
    const summary = JSON.stringify([frame.playlist, frame.videoIds?.length, result.ok, result.error,
      result.refresh, result.viewRefresh, result.autoplay, result.playback_synced, view]);
    if (summary !== lastReport) {
      lastReport = summary;
      report({type: 'queue-report', version: chrome.runtime?.getManifest?.().version ?? '',
        playlist: String(frame.playlist || '').slice(0, 64), songs: frame.videoIds?.length ?? 0,
        ok: result.ok === true, error: String(result.error || '').slice(0, 200),
        refresh: String(result.refresh ?? '').slice(0, 120), viewRefresh: String(result.viewRefresh ?? '').slice(0, 120),
        autoplay: String(result.autoplay ?? '').slice(0, 120), synced: result.playback_synced === true, ...view});
    }
    return {...result, done: result.playback_synced === true && !result.enforce?.needed};
  }

  async function cancelTab(tabId, disconnected = false) {
    if (!chrome.scripting?.executeScript) return;
    await chrome.scripting.executeScript({
      target: {tabId}, world: "MAIN",
      func: disconnected => window.__tcRadioSession?.cancel({disconnected}),
      args: [disconnected],
    });
  }

  async function cancel() {
    forceRefreshAll = false;
    forceRefreshPlaylists.clear();
    return intent.cancel();
  }

  async function reconciled(playlist) {
    if (playlist) {
      if (forceRefreshPlaylists.size >= 32 && !forceRefreshPlaylists.has(playlist)) {
        forceRefreshPlaylists.delete(forceRefreshPlaylists.values().next().value);
      }
      forceRefreshPlaylists.add(playlist);
    } else {
      forceRefreshAll = true;
    }
    const gen = ++forceRefreshGeneration;
    const result = await intent.tick({resetBackoff: true});
    // If an older tick was already in flight before this forced refresh was
    // latched, run one immediate follow-up pass to attempt the forced refresh.
    const stillForced = forceRefreshAll || (!!playlist && forceRefreshPlaylists.has(playlist));
    if (stillForced && lastAttemptedForceGeneration < gen) {
      return intent.tick({resetBackoff: true});
    }
    return result;
  }

  async function settled(playlist) {
    const active = await intent.activeFrame();
    if (playlist && active?.playlist === playlist) {
      return reconciled(playlist);
    }
    return intent.tick({resetBackoff: true});
  }

  return {update: intent.set, stage: intent.stage, tick: intent.tick, reconciled, settled, cancel, cancelTab};
}
