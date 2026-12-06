// The app sends desired queue state once, without a completion handshake.
// This extension owner retains it and privately verifies/retries native work;
// no queue result or snapshot is sent back to drive application decisions.
function createRadioSession({pickTab, warn, report = () => false}) {
  let lastReport = '';
  const intent = createRetainedIntent({key: 'radio-intent', apply, warn});

  async function apply(frame, {current}) {
    let result;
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
        func: frame => window.__tcRadioSession.update(frame),
        args: [{playlist: frame.playlist, videoIds: frame.videoIds, refresh: !!frame.refresh,
          removedCurrent: frame.removedCurrent ?? null, advanceFrom: frame.advanceFrom ?? null,
          seedPlayback: frame.seedPlayback ?? null}],
      });
      result = results[0]?.result || {ok: false, error: "The playlist observer returned no result."};
    } catch (error) {
      result = {ok: false, error: String(error?.message || error)};
    }
    // This result remains between the MAIN companion and its worker. Only the
    // explicit YouTube/local handoff elsewhere may coordinate with the app.
    // The log-only report below is a diagnostic for the application log; the
    // app never reads it to decide, retry, complete or acknowledge anything.
    const native = result.native || {};
    const view = {nativeSongs: native.videoIds?.length ?? null, nativePlaylists: (native.playlistIds || []).join(',').slice(0, 120),
      nativeIndex: native.selectedIndex ?? null, playerPlaylist: String(result.player?.playlist_ytm_id ?? '').slice(0, 64),
      playerVideo: String(result.player?.video_id ?? '').slice(0, 16), attempts: result.refreshRequest?.attempts ?? null,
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
    return {...result, done: result.playback_synced === true};
  }

  return {update: intent.set, tick: intent.tick, cancel: intent.cancel};
}
