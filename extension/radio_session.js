// MAIN-world execution for one-way saved-playlist commands. Native verification
// and retries stay inside the extension; they never complete an app handshake.
// Ask Music to fetch the saved playlist; never supply playback items ourselves.
(() => {
  const VERSION = 25;
  if (window.__tcRadioSession?.version === VERSION) return;
  let expected = null;
  let removedCurrent = null;
  let advanceFrom = null;
  let lastRefresh = "";
  let lastRefreshAt = 0;
  let lastAutoplayClick = 0;
  let refreshAttempts = 0;
  let refreshError = null;
  let lastViewRefresh = "";
  let viewRefreshError = null;
  const events = [];
  const lifetime = new AbortController();
  window.__tcRadioSession?.dispose?.();

  function queueElement() {
    return document.querySelector("ytmusic-player-queue");
  }

  function renderer(entry) {
    return entry?.playlistPanelVideoRenderer ||
      entry?.playlistPanelVideoWrapperRenderer?.primaryRenderer?.playlistPanelVideoRenderer;
  }

  function nativePlayback() {
    // Music owns the playback order in its application store. The embedded
    // video's getPlaylist() can describe a different/stale list.
    const queue = queueElement()?.queue || queueElement()?.polymerController?.queue;
    let state;
    try { state = queue?.store?.store?.getState?.()?.queue; } catch (_) {}
    if (!Array.isArray(state?.items)) return {available: false};
    const items = state.items.map(renderer);
    const selectedIndex = state.selectedItemIndex;
    const selected = Number.isSafeInteger(selectedIndex) && selectedIndex >= 0 ? state.items[selectedIndex] : null;
    const primary = renderer(selected);
    const endpoint = primary?.navigationEndpoint?.watchEndpoint;
    const counterparts = selected?.playlistPanelVideoWrapperRenderer?.counterpart;
    return {
      available: true,
      videoIds: items.map(item => item?.videoId || ""),
      playlistIds: [...new Set(items.map(item => item?.navigationEndpoint?.watchEndpoint?.playlistId).filter(Boolean))],
      selectedIndex: state.selectedItemIndex ?? null,
      selectedItem: primary ? {
        videoId: primary.videoId, playlist: endpoint?.playlistId, index: endpoint?.index,
        counterparts: Array.isArray(counterparts) ? counterparts
          .map(item => item?.counterpartRenderer?.playlistPanelVideoRenderer?.videoId).filter(Boolean) : [],
      } : null,
      autoplay: typeof state.autoplay === "boolean" ? state.autoplay : null,
      autoPlaying: typeof queue.autoPlaying === "boolean" ? queue.autoPlaying : null,
      automixVideoIds: Array.isArray(state.automixItems) ? state.automixItems
        .map(item => renderer(item)?.videoId).filter(Boolean) : [],
      stateKeys: Object.keys(state),
    };
  }

  function currentEndpoint(app = document.querySelector("ytmusic-app")?.polymerController) {
    return app?.getState?.()?.playerPage?.playerPageWatchNextResponse?.currentVideoEndpoint;
  }

  function player() {
    let api = document.querySelector("#movie_player");
    if (typeof api?.getVideoData !== "function") api = document.querySelector("ytmusic-player")?.playerApi;
    const video = document.querySelector("#movie_player video") ||
      document.querySelector("ytmusic-player video") || document.querySelector("video");
    let videoId = api?.getVideoData?.()?.video_id || "";
    let playlist = api?.getPlaylistId?.() || "";
    let ended = !!video?.ended, error = video?.error ? `media error ${video.error.code}` : null;
    try {
      const state = api?.getPlayerState?.();
      ended ||= state === 0;
      const response = api?.getPlayerResponse?.();
      const rawStatus = response?.playabilityStatus?.status;
      const status = typeof rawStatus === "string" ? rawStatus.trim() : "";
      const responseId = response?.videoDetails?.videoId;
      const blocked = status && status !== "OK" && (video ? video.paused : state !== 1);
      if (blocked || ((error || ended) && (!videoId || !playlist))) {
        // An unavailable video may have no loaded player identity. Anchor the
        // response to the current watch endpoint and the URL, or to the
        // loaded player when browsing away from the watch page.
        const watch = currentEndpoint()?.watchEndpoint;
        const url = new URL(location.href);
        const currentWatch = url.pathname === "/watch"
          ? watch?.videoId === url.searchParams.get("v") && watch?.playlistId === url.searchParams.get("list")
          : videoId && playlist;
        if (currentWatch && watch?.videoId && watch.playlistId &&
            (!videoId || videoId === watch.videoId) && (!playlist || playlist === watch.playlistId) &&
            (!responseId || responseId === watch.videoId)) {
          videoId = watch.videoId;
          playlist = watch.playlistId;
          if (blocked) error = status;
        }
      }
    } catch (_) {}
    let brandKnown = false, brandId = "";
    try {
      const config = window.ytcfg;
      if (config?.get) {
        const delegated = config.get("DELEGATED_SESSION_ID");
        if ((typeof delegated === "string" && delegated) || config.get("LOGGED_IN") === true) {
          brandKnown = true;
          brandId = delegated || "";
        }
      }
    } catch (_) {}
    return {
      video_id: videoId,
      playlist_ytm_id: playlist,
      brand_known: brandKnown,
      brand_id: brandId,
      paused: !video || video.paused || ended || !!error,
      ended, error,
      position: video?.currentTime || 0,
      duration: Number.isFinite(video?.duration) ? video.duration : null,
      loadedVideoIds: api?.getPlaylist?.() || [],
    };
  }

  function switches() {
    return [...document.querySelectorAll(
      'ytmusic-app tp-yt-paper-toggle-button#automix, ' +
      'ytmusic-player-queue tp-yt-paper-toggle-button, ytmusic-player-queue [role="switch"], ' +
      'ytmusic-player-queue input[type="checkbox"]'
    )];
  }

  function switchInfo(el) {
    const aria = el.getAttribute("aria-checked") ?? el.getAttribute("aria-pressed");
    return {
      tag: el.localName, id: el.id,
      label: el.getAttribute("aria-label") || el.getAttribute("title") || el.textContent.trim().slice(0, 120),
      checked: aria === "true" ? true : aria === "false" ? false :
        typeof el.checked === "boolean" ? el.checked : null,
      parent: el.parentElement?.id || "",
    };
  }

  function autoplayOff() {
    const el = switches().find(el => {
      const info = switchInfo(el);
      return /autoplay|auto.?mix|reproducci.n autom.tica/i.test([info.id, info.label, info.parent].join(" "));
    });
    if (!el) return "switch not identified";
    const info = switchInfo(el);
    if (info.checked === false) return "off";
    if (info.checked !== true) return "switch state unknown";
    if (el.disabled || el.getAttribute("aria-disabled") === "true") return "switch disabled";
    if (Date.now() - lastAutoplayClick < 3000) return "waiting for switch";
    lastAutoplayClick = Date.now();
    el.click();
    return switchInfo(el).checked === false ? "off" : "waiting for switch";
  }

  function matchesPlaylist(url, playlist) {
    try {
      const u = new URL(url, location.href);
      return u.origin === location.origin && ((u.pathname === "/playlist" && u.searchParams.get("list") === playlist) ||
        u.pathname === `/browse/VL${playlist}`);
    } catch (_) { return false; }
  }

  function sidebarLink(playlist) {
    const links = document.querySelectorAll("ytmusic-guide-renderer a[href], ytmusic-guide-entry-renderer a[href]");
    for (const link of links) if (matchesPlaylist(link.href, playlist)) return link;
    const entries = document.querySelectorAll("ytmusic-guide-entry-renderer");
    for (const entry of entries) {
      const endpoint = entry.data?.navigationEndpoint || entry.polymerController?.data?.navigationEndpoint;
      if (endpoint?.browseEndpoint?.browseId === `VL${playlist}`) return entry;
    }
    return null;
  }

  function refresh() {
    const current = player();
    if (!expected) return "different playlist playing";
    const seed = expected.seedPlayback;
    // Music rewrites the watch URL as its single-page player settles. The
    // navigation entry identifies the document we actually launched, even
    // after that rewrite removes tcPlayback. A token on a later SPA URL must
    // never authorize attaching an unrelated document's audio.
    const documentUrl = window.performance?.getEntriesByType?.('navigation')?.[0]?.name || location.href;
    const attachingSeed = current.playlist_ytm_id !== expected.playlist &&
      seed?.playbackId && new URL(documentUrl).searchParams.get('tcPlayback') === seed.playbackId &&
      current.video_id === seed.videoId && expected.videoIds.includes(current.video_id) &&
      expected.videoIds.indexOf(current.video_id) === expected.videoIds.lastIndexOf(current.video_id) && !current.paused;
    if (current.playlist_ytm_id !== expected.playlist && !attachingSeed) return "different playlist playing";
    if (playbackMatches()) {
      // A later stale response can make this saved version diverge again.
      // A confirmed refresh ends its retry budget so that drift is repairable.
      lastRefresh = "";
      refreshError = null;
      return "confirmed";
    }
    const native = nativePlayback();
    const slot = playbackSlot(current, native);
    // A fetch anchored to a deleted row can restart Music at the first saved
    // song. Let this song finish and use the saved successor for recovery.
    if (slot?.removed) return "waiting for current song to finish";
    const savedIndex = expected.videoIds.indexOf(current.video_id);
    // The watch endpoint below can anchor a unique saved song if Music's
    // selected row is absent. Private completion still requires native readback.
    const missingRow = !native.selectedItem && current.video_id && savedIndex >= 0 &&
      expected.videoIds.lastIndexOf(current.video_id) === savedIndex &&
      (!native.playlistIds || native.playlistIds.every(id => id === expected.playlist));
    if (!slot && !missingRow && !attachingSeed) return "current song is not in saved playlist";
    const app = document.querySelector("ytmusic-app")?.polymerController;
    if (typeof app?.handleQueueUpdateCommand !== "function") return "native playlist refresh unavailable";
    let endpoint;
    try {
      endpoint = currentEndpoint(app);
    } catch (_) { return "playback endpoint unavailable"; }
    // A bare-song endpoint omits playlistId or sets it to null, while the
    // player reports the same absence as "". Normalize that optional identity
    // without relaxing the launched-document token or exact sounding-song guard.
    if ((endpoint?.watchEndpoint?.playlistId ?? '') !== (attachingSeed ? current.playlist_ytm_id : expected.playlist) ||
        endpoint?.watchEndpoint?.videoId !== current.video_id) return "waiting for current playback endpoint";

    const key = JSON.stringify([expected, current.video_id]);
    if (lastRefresh !== key) {
      lastRefresh = key;
      lastRefreshAt = 0;
      refreshAttempts = 0;
      refreshError = null;
    }
    if (refreshAttempts && Date.now() - lastRefreshAt < 8000) return "waiting for native playlist refresh";
    // The worker's retained-intent lifetime bounds this execution. Throttle
    // local fetches here, but keep trying within that lifetime if provider
    // membership becomes readable later; the app never polls or retries it.

    // A watch navigation to the current song only seeks/selects the old item.
    // Music's native fetch handler instead reads the saved playlist from /next
    // and reconciles its own playback items, retaining the selected item.
    // In this handler index selects a steering chip, so omit the track index.
    // No seek, play, pause, track array, or direct store mutation is involved.
    const {index, startTimeSeconds, ...watch} = endpoint.watchEndpoint;
    // Seed playback has already begun. Fetch the saved
    // queue around that same song; never seek, navigate, pause or play it again.
    const fetchEndpoint = attachingSeed
      ? {watchEndpoint: {videoId: current.video_id, playlistId: expected.playlist}}
      : {...endpoint, watchEndpoint: watch};
    lastRefreshAt = Date.now();
    refreshAttempts++;
    try {
      app.handleQueueUpdateCommand({
        queueUpdateCommand: {fetchContentsCommand: fetchEndpoint},
      });
      refreshError = null;
      return "requested";
    } catch (error) {
      refreshError = `native playlist refresh failed: ${String(error?.message || error).slice(0, 300)}`;
      return refreshError;
    }
  }

  function playbackSlot(current, native, queue = expected) {
    const item = native.selectedItem;
    if (!queue || current.playlist_ytm_id !== queue.playlist || !native.available ||
        item?.playlist !== queue.playlist || !current.video_id ||
        (item.videoId !== current.video_id && !item.counterparts.includes(current.video_id))) return null;
    // A wrapper proves only this selected occurrence, never recording identity.
    // Use its original saved index for repeats; Music can reindex a trimmed
    // queue. A unique exact video still identifies its saved occurrence when
    // that endpoint index describes the loaded window instead.
    const ids = queue.videoIds;
    const loadedIndex = native.selectedIndex;
    if (queue === expected && removedCurrent?.videoId === current.video_id && item.videoId === current.video_id &&
        native.videoIds[loadedIndex] === current.video_id && !ids.includes(current.video_id) &&
        native.playlistIds.every(id => id === expected.playlist)) {
      const savedIndex = removedCurrent.afterIndex;
      if (Number.isSafeInteger(savedIndex) && savedIndex >= 0 && savedIndex < ids.length) {
        return {savedIndex, loadedIndex, removed: true};
      }
    }
    const savedIds = [item.videoId, current.video_id, ...item.counterparts].filter(id => ids.includes(id));
    let savedIndex = item.index;
    if (savedIndex === undefined) {
      savedIndex = ids.findIndex(id => savedIds.includes(id));
      if (savedIndex < 0 || ids.findLastIndex(id => savedIds.includes(id)) !== savedIndex) return null;
    } else if (!Number.isSafeInteger(savedIndex) || savedIndex < 0 || !savedIds.includes(ids[savedIndex])) {
      const uniqueIndex = ids.indexOf(current.video_id);
      if (queue !== expected || item.videoId !== current.video_id || uniqueIndex < 0 ||
          ids.lastIndexOf(current.video_id) !== uniqueIndex ||
          !native.playlistIds.every(id => id === queue.playlist)) return null;
      savedIndex = uniqueIndex;
    }
    return {savedIndex, loadedIndex};
  }

  function playbackMatches() {
    if (!expected) return false;
    const current = player();
    if (current.playlist_ytm_id !== expected.playlist) return false;
    const native = nativePlayback();
    if (!native.available) return false;
    if (native.playlistIds.length && !native.playlistIds.includes(expected.playlist)) return false;
    const slot = playbackSlot(current, native);
    if (!slot) return false;
    const {savedIndex, loadedIndex} = slot;
    const saved = expected.videoIds.slice(savedIndex + 1);
    const loaded = native.videoIds.slice(loadedIndex + 1);
    return saved.length === loaded.length && saved.every((id, index) => id === loaded[index]);
  }

  function advanceSaved(event, manual = false) {
    const video = document.querySelector('#movie_player video') ||
      document.querySelector('ytmusic-player video') || document.querySelector('video');
    if (!advanceFrom || !video || (!manual && !video.ended) ||
        (!manual && event && event.target !== video)) return;
    const current = player(), native = nativePlayback();
    const slot = playbackSlot(current, native);
    if (!slot || slot.removed ||
        !current.brand_known || current.brand_id !== advanceFrom.brandId ||
        document.querySelector('.ad-showing, .ad-interrupting')) return;
    if (advanceFrom.localAfter?.includes(slot.savedIndex)) {
      // The saved YouTube projection omits local audio. Do not let Music
      // jump across that occurrence. Source transitions are the sole app-side
      // state-coordination exception: the shared player monitors this boundary
      // and performs its confirmed all-tabs-pause handoff before local audio.
      event?.preventDefault?.();
      event?.stopImmediatePropagation();
      return;
    }
    if (!advanceFrom.indices.includes(slot.savedIndex)) return;
    const index = slot.savedIndex + 1, videoId = expected.videoIds[index];
    if (!videoId || native.videoIds[slot.loadedIndex + 1] === videoId) return;
    const app = document.querySelector('ytmusic-app');
    if (!app?.polymerController) return;
    // A delayed /next refresh must not let the old stream choose this song.
    // Use Music's ordinary watch endpoint at the actual media boundary, in
    // this same player/document/playlist. The current song is never sought,
    // paused or replaced before it finishes.
    event?.preventDefault?.();
    event?.stopImmediatePropagation();
    advanceFrom = {...advanceFrom, indices: advanceFrom.indices.filter(index => index !== slot.savedIndex)};
    app.dispatchEvent(new CustomEvent('yt-navigate', {bubbles: true, composed: true, detail: {endpoint: {
      watchEndpoint: {videoId, playlistId: expected.playlist, index},
      commandMetadata: {webCommandMetadata: {
        url: '/watch?' + new URLSearchParams({v: videoId, list: expected.playlist, index}),
      }},
    }}}));
  }

  document.addEventListener('ended', advanceSaved, {capture: true, signal: lifetime.signal});
  // Manual Skip and native autoplay share the same saved boundary. A stale
  // Music queue is repaired here; the app never waits or races it with Play.
  window.addEventListener('tc-next', event => advanceSaved(event, true), {signal: lifetime.signal});

  function playlistRows() {
    return [...document.querySelectorAll("ytmusic-playlist-shelf-renderer ytmusic-responsive-list-item-renderer")];
  }

  function rowVideoId(el) {
    const data = el?.data || el?.polymerController?.data;
    return data?.playlistItemData?.videoId || rowEndpoint(el)?.watchEndpoint?.videoId || "";
  }

  function rowEndpoint(el) {
    const data = el?.data || el?.polymerController?.data;
    // The thumbnail's play action retains saved-playlist context and Music
    // configuration; a row's ordinary navigation link can describe something else.
    return data?.overlay?.musicItemThumbnailOverlayRenderer?.content?.musicPlayButtonRenderer
      ?.playNavigationEndpoint || data?.navigationEndpoint;
  }

  function pageMatches() {
    if (!expected) return false;
    const rows = playlistRows();
    const ids = rows.map(rowVideoId).filter(Boolean);
    return ids.length === expected.videoIds.length &&
      ids.every((id, index) => id === expected.videoIds[index]) &&
      rows.every(el => rowEndpoint(el)?.watchEndpoint?.playlistId === expected.playlist);
  }

  function refreshView() {
    const key = JSON.stringify(expected);
    if (pageMatches()) {
      lastViewRefresh = key;
      viewRefreshError = null;
      return "confirmed";
    }
    if (lastViewRefresh === key) return viewRefreshError || "requested";
    const link = sidebarLink(expected.playlist);
    if (!link) return "playlist link unavailable";
    // Browsing the playlist refreshes its visible rows without selecting a song.
    // Click once per adopted saved version, never on every status poll or retry.
    lastViewRefresh = key;
    viewRefreshError = null;
    try {
      link.click();
      return "clicked";
    } catch (error) {
      viewRefreshError = `playlist view refresh failed: ${String(error?.message || error).slice(0, 300)}`;
      return viewRefreshError;
    }
  }

  function snapshot() {
    const current = player(), native = nativePlayback();
    const slot = playbackSlot(current, native);
    return {
      observerVersion: VERSION,
      expected, player: current, native, switches: switches().map(switchInfo),
      savedIndex: slot && !slot.removed ? slot.savedIndex : null,
      playback_synced: playbackMatches(),
      page_synced: pageMatches(),
      refreshRequest: {attempts: refreshAttempts, error: refreshError},
      viewRefreshError,
      pageVideoIds: playlistRows().map(rowVideoId).filter(Boolean),
      sidebarLinkFound: !!expected && !!sidebarLink(expected.playlist),
    };
  }

  function owners() {
    const result = {};
    for (const tag of ["ytmusic-app", "ytmusic-player-page", "ytmusic-player-queue", "ytmusic-player-bar", "ytmusic-playlist-shelf-renderer"]) {
      const el = document.querySelector(tag);
      if (!el) continue;
      result[tag] = el;
      if (el.polymerController) result[`${tag}.controller`] = el.polymerController;
      for (const key of ["queue", "store", "appStore", "playerApi", "networkManager", "navigator", "playlistPollingHandler"]) {
        const value = el[key] || el.polymerController?.[key];
        if (value) result[`${tag}.${key}`] = value;
      }
    }
    const store = queueElement()?.queue?.store?.store;
    if (store) result["playback.store"] = store;
    return result;
  }

  function methods(obj) {
    const result = {};
    for (let p = obj; p && p !== HTMLElement.prototype && p !== Object.prototype; p = Object.getPrototypeOf(p)) {
      for (const [key, desc] of Object.entries(Object.getOwnPropertyDescriptors(p))) {
        if (/playlist|queue|player|refresh|reload|autoplay|automix|continuation|action|watch|dispatch|state|next|update|fetch|load|navigate|poll|cache|execute|^play/i.test(key) &&
            typeof desc.value === "function" && !(key in result)) {
          result[key] = String(desc.value).slice(0, 2500);
        }
      }
    }
    return result;
  }

  // Read-only trace: endpoint IDs and argument shapes, without auth or headers.
  for (const type of ["yt-action", "yt-navigate"]) {
    document.addEventListener(type, ev => {
      const detail = ev.detail;
      if (!detail || (type === "yt-action" &&
          !/playlist|queue|autoplay|automix|reload|refresh|watch|next/i.test(detail.actionName || ""))) return;
      const watch = detail.endpoint?.watchEndpoint;
      events.push({type, action: detail.actionName,
        endpointKeys: Object.keys(detail.endpoint || {}),
        videoId: watch?.videoId, playlistId: watch?.playlistId,
        args: (Array.isArray(detail.args) ? detail.args : []).map(arg =>
          arg && typeof arg === "object" ? Object.keys(arg) : String(arg).slice(0, 160))});
      if (events.length > 30) events.shift();
    }, {signal: lifetime.signal});
  }

  window.__tcRadioSession = {
    version: VERSION,
    dispose: () => lifetime.abort(),
    cancel() {
      // A local source has acquired playback. Old queue hints cannot own
      // a later ended event or attach themselves to another Music song.
      expected = advanceFrom = removedCurrent = null;
      return {ok: true};
    },
    inspect: (options = {}) => {
      const report = {...snapshot(), events: [...events]};
      const {automixVideoIds, stateKeys, ...native} = report.native;
      report.native = {...native, automixCount: automixVideoIds?.length || 0};
      if (options.methods) {
        report.methods = Object.fromEntries(
          Object.entries(owners()).map(([name, obj]) => [name, methods(obj)]));
        report.playlistLinks = playlistRows().map(el => {
          const endpoint = rowEndpoint(el);
          return {videoId: rowVideoId(el), endpointKeys: Object.keys(endpoint || {}), watch: endpoint?.watchEndpoint};
        });
      }
      return report;
    },
    source: (owner, method) => String(owners()[owner]?.[method] || "method not found"),
    recoveryCurrent(playlist, videoId) {
      const current = player();
      return current.playlist_ytm_id === playlist && current.video_id === videoId &&
        (current.ended || !!current.error);
    },
    refresh,
    update(frame) {
      expected = {playlist: frame.playlist, videoIds: frame.videoIds, seedPlayback: frame.seedPlayback};
      removedCurrent = frame.removedCurrent;
      advanceFrom = frame.advanceFrom ?? null;
      const current = player();
      const matching = current.playlist_ytm_id === frame.playlist;
      const autoplay = matching ? autoplayOff() : "waiting for session playlist";
      const refreshed = frame.refresh ? refresh() : "not requested";
      // The native refresh and browse page have independent state. Wait for the
      // private native adoption before refreshing the visible playlist. This
      // execution state is never sent to the app as completion evidence.
      const viewRefresh = matching && playbackMatches() ? refreshView() : "waiting for playback refresh";
      return {...snapshot(), ok: true, autoplay, refresh: refreshed, viewRefresh};
    },
  };
})();
