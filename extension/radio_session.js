// MAIN-world execution for one-way saved-playlist commands. Native verification
// and retries stay inside the extension; they never complete an app handshake.
// Ask Music to fetch the saved playlist; never supply playback items ourselves.
(() => {
  const VERSION = 32;
  if (window.__tcRadioSession?.version === VERSION) return;
  let expected = null;
  let advanceFrom = null;
  let observedAliases = new Map();
  let lastRefresh = "";
  let lastRefreshAt = 0;
  let lastRefreshForced = false;
  let lastAutoplayClick = 0;
  let refreshAttempts = 0;
  let refreshError = null;
  let lastViewRefresh = "";
  let viewRefreshError = null;
  let lastEnforced = "";
  const retiredEnforce = new Set();
  const lifetime = new AbortController();
  window.__tcRadioSession?.dispose?.();

  function queueElement() {
    return document.querySelector("ytmusic-player-queue");
  }

  function renderer(entry) {
    return entry?.playlistPanelVideoRenderer ||
      entry?.playlistPanelVideoWrapperRenderer?.primaryRenderer?.playlistPanelVideoRenderer;
  }

  function itemIds(entry) {
    const primary = renderer(entry);
    const ids = [];
    if (primary?.videoId) ids.push(primary.videoId);
    const counterparts = entry?.playlistPanelVideoWrapperRenderer?.counterpart;
    if (Array.isArray(counterparts)) {
      for (const item of counterparts) {
        const id = item?.counterpartRenderer?.playlistPanelVideoRenderer?.videoId;
        if (id && !ids.includes(id)) ids.push(id);
      }
    }
    return ids;
  }

  function nativePlayback() {
    // Music owns the playback order in its application store. The embedded
    // video's getPlaylist() can describe a different/stale list.
    const queue = queueElement()?.queue || queueElement()?.polymerController?.queue;
    let state;
    try { state = queue?.store?.store?.getState?.()?.queue; } catch (_) {}
    if (!Array.isArray(state?.items)) return {available: false};
    const items = state.items.map(renderer);
    const itemVideoIds = state.items.map(itemIds);
    const selectedIndex = state.selectedItemIndex;
    const selected = Number.isSafeInteger(selectedIndex) && selectedIndex >= 0 ? state.items[selectedIndex] : null;
    const primary = renderer(selected);
    const endpoint = primary?.navigationEndpoint?.watchEndpoint;
    const counterparts = selected?.playlistPanelVideoWrapperRenderer?.counterpart;
    return {
      available: true,
      videoIds: items.map(item => item?.videoId || ""),
      itemVideoIds,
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

  function expectedIdsAt(index, queue = expected) {
    if (!queue || !Number.isSafeInteger(index) || index < 0 || index >= queue.videoIds.length) return [];
    const group = queue.videoIdGroups?.[index];
    if (Array.isArray(group) && group.length) return group;
    const id = queue.videoIds[index];
    return id ? [id] : [];
  }

  function expectedMatchesId(index, videoId, queue = expected) {
    return !!videoId && expectedIdsAt(index, queue).includes(videoId);
  }

  function expectedMatchesAny(index, ids, queue = expected) {
    const allowed = expectedIdsAt(index, queue);
    return allowed.length > 0 && ids.some(id => id && allowed.includes(id));
  }

  function expectedIndicesFor(ids, queue = expected) {
    const matches = [];
    if (!queue) return matches;
    for (let i = 0; i < queue.videoIds.length; i++) {
      if (expectedMatchesAny(i, ids, queue)) matches.push(i);
    }
    return matches;
  }

  function nativeIdsAt(native, index) {
    const group = native?.itemVideoIds?.[index];
    const base = Array.isArray(group) && group.length ? group : (native?.videoIds?.[index] ? [native.videoIds[index]] : []);
    if (!observedAliases.size || !base.length) return base;
    const ids = [...base];
    for (const id of base) {
      const alias = observedAliases.get(id);
      if (alias && !ids.includes(alias)) ids.push(alias);
    }
    return ids;
  }

  function slotMatches(native, nativeIdx, savedIdx, queue = expected) {
    const allowed = expectedIdsAt(savedIdx, queue);
    return allowed.length > 0 && nativeIdsAt(native, nativeIdx).some(id => allowed.includes(id));
  }

  function playlistMatches(current, native, queue = expected) {
    if (!queue) return false;
    if (current.playlist_ytm_id === queue.playlist) return true;
    // When playback starts as a bare song before playlist creation completes,
    // handleQueueUpdateCommand attaches the saved playlist to ytmusic-player-queue
    // while #movie_player.getPlaylistId() can remain "". Accept native queue
    // ownership only when the player reports no conflicting playlist and the
    // loaded queue belongs exclusively to queue.playlist.
    return current.playlist_ytm_id === "" && !!native?.available &&
      native.selectedItem?.playlist === queue.playlist &&
      native.playlistIds.length > 0 &&
      native.playlistIds.every(id => id === queue.playlist);
  }

  function refresh(forceRefresh = false) {
    const current = player();
    if (!expected) return "different playlist playing";
    const native = nativePlayback();
    const matchedPlaylist = playlistMatches(current, native);
    const seed = expected.seedPlayback;
    // Music rewrites the watch URL as its single-page player settles. The
    // navigation entry identifies the document we actually launched, even
    // after that rewrite removes tcPlayback. A token on a later SPA URL must
    // never authorize attaching an unrelated document's audio.
    const documentUrl = window.performance?.getEntriesByType?.('navigation')?.[0]?.name || location.href;
    const seedMatches = expectedIndicesFor([current.video_id]);
    const attachingSeed = !matchedPlaylist && current.playlist_ytm_id !== expected.playlist &&
      seed?.playbackId && new URL(documentUrl).searchParams.get('tcPlayback') === seed.playbackId &&
      current.video_id === seed.videoId && seedMatches.length === 1 && !current.paused;
    if (!matchedPlaylist && !attachingSeed) return "different playlist playing";
    if (playbackMatches()) {
      // A later stale response can make this saved version diverge again.
      // A confirmed refresh ends its retry budget so that drift is repairable.
      lastRefresh = "";
      lastRefreshForced = false;
      refreshError = null;
      return "confirmed";
    }
    const slot = playbackSlot(current, native);
    const currentMatches = expectedIndicesFor([current.video_id]);
    // The watch endpoint below can anchor a unique saved song if Music's
    // selected row is absent. Private completion still requires native readback.
    const missingRow = current.playlist_ytm_id === expected.playlist && !native.selectedItem &&
      current.video_id && currentMatches.length === 1 &&
      (!native.playlistIds || native.playlistIds.every(id => id === expected.playlist));
    if (!slot && !missingRow && !attachingSeed) {
      if (!native.available) return "native queue unavailable";
      if (!currentMatches.length &&
          !native.selectedItem?.counterparts?.includes(current.video_id)) {
        return "current song is not in saved playlist";
      }
      return "waiting for native slot match";
    }
    const app = document.querySelector("ytmusic-app")?.polymerController;
    if (typeof app?.handleQueueUpdateCommand !== "function") return "native playlist refresh unavailable";
    let endpoint = null;
    try {
      endpoint = currentEndpoint(app);
    } catch (_) {}
    const watchEndpoint = endpoint?.watchEndpoint || null;
    const endpointPlaylist = watchEndpoint?.playlistId ?? '';
    const endpointVideo = watchEndpoint?.videoId || '';
    // Do not handshake or wait on YouTube's watch-next endpoint when it is absent
    // (or omits playlistId while #movie_player already owns expected.playlist).
    // Only refuse when YouTube's endpoint actively conflicts on another song or
    // another non-empty playlist.
    const hasEndpointConflict =
      (endpointVideo && endpointVideo !== current.video_id) ||
      (attachingSeed
        ? endpointPlaylist !== current.playlist_ytm_id
        : Boolean(endpointPlaylist) && endpointPlaylist !== expected.playlist);
    if (hasEndpointConflict) return "waiting for current playback endpoint";

    const key = JSON.stringify([expected, current.video_id]);
    if (lastRefresh !== key) {
      lastRefresh = key;
      lastRefreshAt = 0;
      lastRefreshForced = false;
      refreshAttempts = 0;
      refreshError = null;
    }
    const cooldownMs = lastRefreshForced ? 2000 : 8000;
    if (!forceRefresh && refreshAttempts && Date.now() - lastRefreshAt < cooldownMs) return "waiting for native playlist refresh";
    // The worker's retained-intent lifetime bounds this execution. Throttle
    // local fetches here, but keep trying within that lifetime if provider
    // membership becomes readable later; the app never polls or retries it.

    // A watch navigation to the current song only seeks/selects the old item.
    // Music's native fetch handler instead reads the saved playlist from /next
    // and reconciles its own playback items, retaining the selected item.
    // In this handler index selects a steering chip, so omit the track index.
    // No seek, play, pause, track array, or direct store mutation is involved.
    const useFullEndpoint = !attachingSeed && watchEndpoint && watchEndpoint.playlistId === expected.playlist;
    let fetchEndpoint;
    if (useFullEndpoint) {
      const {index, startTimeSeconds, ...watch} = watchEndpoint;
      fetchEndpoint = {...endpoint, watchEndpoint: watch};
    } else {
      // Enforce our desired playlist directly from the confirmed player song.
      fetchEndpoint = {watchEndpoint: {videoId: current.video_id, playlistId: expected.playlist}};
    }
    lastRefreshAt = Date.now();
    lastRefreshForced = forceRefresh;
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
    if (!queue || !playlistMatches(current, native, queue) || !native.available ||
        item?.playlist !== queue.playlist || !current.video_id) return null;
    const loadedIndex = native.selectedIndex;
    const directRowMatch = item.videoId === current.video_id || item.counterparts.includes(current.video_id);
    const aliasRowMatch = !directRowMatch && queue.videoIds.some((_, i) =>
      expectedMatchesId(i, item.videoId, queue) && expectedMatchesId(i, current.video_id, queue));
    let playerSubstitutedIndex = null;
    if (!directRowMatch && !aliasRowMatch) {
      // YouTube Music can substitute the playing audio/video stream inside
      // #movie_player without listing playerVideo in wrapper.counterpart.
      // Only accept when playerVideo uniquely identifies a saved slot on this
      // exact playlist and aligns with the selected row's position.
      const uniqueMatches = queue === expected && native.playlistIds.every(id => id === queue.playlist)
        ? expectedIndicesFor([current.video_id], queue) : [];
      if (uniqueMatches.length === 1 &&
          (item.index === uniqueMatches[0] || (item.index === undefined && loadedIndex === uniqueMatches[0]) ||
            loadedIndex === uniqueMatches[0])) {
        playerSubstitutedIndex = uniqueMatches[0];
        if (item.videoId && current.video_id && item.videoId !== current.video_id) {
          observedAliases.set(item.videoId, current.video_id);
        }
      } else {
        return null;
      }
    }
    // A wrapper proves only this selected occurrence, never recording identity.
    // Use its original saved index for repeats; Music can reindex a trimmed
    // queue. A unique exact video still identifies its saved occurrence when
    // that endpoint index describes the loaded window instead.
    const ids = queue.videoIds;
    if (playerSubstitutedIndex !== null) {
      return {savedIndex: playerSubstitutedIndex, loadedIndex};
    }
    const rowIds = [item.videoId, current.video_id, ...item.counterparts].filter(Boolean);
    let savedIndex = item.index;
    if (savedIndex === undefined) {
      const matches = expectedIndicesFor(rowIds, queue);
      if (matches.length !== 1) return null;
      savedIndex = matches[0];
    } else if (!Number.isSafeInteger(savedIndex) || savedIndex < 0 || !expectedMatchesAny(savedIndex, rowIds, queue)) {
      const uniqueMatches = expectedIndicesFor([current.video_id], queue);
      if (queue !== expected || (!directRowMatch && !aliasRowMatch) ||
          (item.videoId !== current.video_id && !aliasRowMatch) ||
          uniqueMatches.length !== 1 ||
          !native.playlistIds.every(id => id === queue.playlist)) return null;
      savedIndex = uniqueMatches[0];
    }
    return {savedIndex, loadedIndex};
  }

  function playbackMatches() {
    if (!expected) return false;
    const current = player();
    const native = nativePlayback();
    if (!native.available || !playlistMatches(current, native)) return false;
    if (native.playlistIds.length && !native.playlistIds.includes(expected.playlist)) return false;
    const slot = playbackSlot(current, native);
    if (!slot) return false;
    const {savedIndex, loadedIndex} = slot;
    const savedLen = expected.videoIds.length - (savedIndex + 1);
    const loadedLen = native.videoIds.length - (loadedIndex + 1);
    if (savedLen !== loadedLen) return false;
    for (let i = 0; i < savedLen; i++) {
      if (!slotMatches(native, loadedIndex + 1 + i, savedIndex + 1 + i)) return false;
    }
    // Music may trim older played rows from the front of a long queue
    // (loadedIndex <= savedIndex), but extra or mismatched rows before the
    // current song mean unremoved tracks are still sitting in the native queue.
    if (loadedIndex > savedIndex) return false;
    const offset = savedIndex - loadedIndex;
    for (let i = 0; i < loadedIndex; i++) {
      if (!slotMatches(native, i, offset + i)) return false;
    }
    return true;
  }

  function advanceSaved(event, manual = false) {
    const video = document.querySelector('#movie_player video') ||
      document.querySelector('ytmusic-player video') || document.querySelector('video');
    if (!advanceFrom || !video || (!manual && !video.ended) ||
        (!manual && event && event.target !== video)) return;
    const current = player(), native = nativePlayback();
    let slot = playbackSlot(current, native);
    if (!slot && expected && current.video_id) {
      const matches = expectedIndicesFor([current.video_id]);
      const missingRow = current.playlist_ytm_id === expected.playlist && !native.selectedItem &&
        matches.length === 1 && (!native.playlistIds || native.playlistIds.every(id => id === expected.playlist));
      const seed = expected.seedPlayback;
      const documentUrl = window.performance?.getEntriesByType?.('navigation')?.[0]?.name || location.href;
      const attachingSeed = current.playlist_ytm_id !== expected.playlist &&
        seed?.playbackId && new URL(documentUrl).searchParams.get('tcPlayback') === seed.playbackId &&
        current.video_id === seed.videoId && matches.length === 1;
      if (missingRow || attachingSeed) slot = {savedIndex: matches[0], loadedIndex: -1};
    }
    if (!slot ||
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
    if (!videoId || (slot.loadedIndex >= 0 && slotMatches(native, slot.loadedIndex + 1, index))) return;
    const app = document.querySelector('ytmusic-app');
    if (!app?.polymerController) return;
    // If unremoved tracks still sit ahead of the newly appended successor in
    // Music's loaded queue, target its actual loaded position and native row ID
    // rather than a stale index pointing at a discarded song.
    let nativeIndex = -1;
    const nativeIds = native.videoIds || [];
    if (slot.loadedIndex >= 0) {
      for (let i = slot.loadedIndex + 1; i < nativeIds.length; i++) {
        if (slotMatches(native, i, index)) {
          nativeIndex = i;
          break;
        }
      }
    }
    const directNative = slot.loadedIndex >= 0 && index > slot.loadedIndex && slotMatches(native, index, index);
    const watchIndex = directNative ? index
      : nativeIndex > slot.loadedIndex ? nativeIndex
      : index;
    const navVideoId = (directNative || nativeIndex > slot.loadedIndex)
      ? (nativeIds[watchIndex] || videoId) : videoId;
    // A delayed /next refresh must not let the old stream choose this song.
    // Use Music's ordinary watch endpoint at the actual media boundary, in
    // this same player/document/playlist. The current song is never sought,
    // paused or replaced before it finishes.
    event?.preventDefault?.();
    event?.stopImmediatePropagation();
    advanceFrom = {...advanceFrom, indices: advanceFrom.indices.filter(index => index !== slot.savedIndex)};
    app.dispatchEvent(new CustomEvent('yt-navigate', {bubbles: true, composed: true, detail: {endpoint: {
      watchEndpoint: {videoId: navVideoId, playlistId: expected.playlist, index: watchIndex},
      commandMetadata: {webCommandMetadata: {
        url: '/watch?' + new URLSearchParams({v: navVideoId, list: expected.playlist, index: watchIndex}),
      }},
    }}}));
  }

  function onEndedGuard(event) {
    // Suppress Music's native autoplay on `ended` ONLY when:
    // 1. The next saved track is local audio (`localAfter`), OR
    // 2. Music's loaded native queue has a known-stale next row that disagrees
    //    with `expected` (e.g. after a stream switch while /next is pending).
    // Always notify our sensor first so `playback_ended` fires immediately and
    // the backend drives the next track via `enforceNext`.
    const video = document.querySelector('#movie_player video') ||
      document.querySelector('ytmusic-player video') || document.querySelector('video');
    if (!expected || !video || !video.ended ||
        (event && event.target !== video)) return;
    const current = player(), native = nativePlayback();
    let slot = playbackSlot(current, native);
    if (!slot && current.video_id) {
      const matches = expectedIndicesFor([current.video_id]);
      const missingRow = current.playlist_ytm_id === expected.playlist && !native.selectedItem &&
        matches.length === 1 && (!native.playlistIds || native.playlistIds.every(id => id === expected.playlist));
      if (missingRow) slot = {savedIndex: matches[0], loadedIndex: -1};
    }
    if (!slot || document.querySelector('.ad-showing, .ad-interrupting')) return;
    const brandOk = !advanceFrom || (current.brand_known && current.brand_id === advanceFrom.brandId);
    if (!brandOk) return;
    const isLocalNext = Boolean(advanceFrom?.localAfter?.includes(slot.savedIndex));
    const hasNativeNext = slot.loadedIndex >= 0 && slot.loadedIndex + 1 < (native.videoIds?.length || 0);
    const hasExpectedNext = slot.savedIndex + 1 < expected.videoIds.length;
    const isStaleNativeNext = hasNativeNext && hasExpectedNext &&
      !slotMatches(native, slot.loadedIndex + 1, slot.savedIndex + 1);
    if (!isLocalNext && !isStaleNativeNext) return;
    // Notify our sensor before stopping propagation so playback_ended / mixed-ended always fire.
    try { window.__tcNowPoller?.onEnded?.(event); } catch (_) {}
    event?.preventDefault?.();
    event?.stopImmediatePropagation();
  }

  function enforceNextPlayback(target, current, native) {
    if (!target || !expected || !target.videoId) return {status: 'not requested', needed: false};
    const enforceKey = `${expected.playlist}:${target.index}:${target.videoId}:${target.endedVideoId || ''}`;
    if (retiredEnforce.has(enforceKey)) return {status: 'confirmed', needed: false};
    const targetIds = expectedIdsAt(target.index);
    const allowed = targetIds.length ? targetIds : [target.videoId];
    const onPlaylist = current.playlist_ytm_id === expected.playlist || playlistMatches(current, native);
    const onTarget = allowed.includes(current.video_id) && !current.ended && onPlaylist;
    // If playback has already moved past target.index on this playlist, retire without yanking back.
    const pastTarget = onPlaylist && current.video_id &&
      expectedIndicesFor([current.video_id]).some(i => i > target.index);
    if (onTarget || pastTarget) {
      retiredEnforce.add(enforceKey);
      if (lastEnforced === enforceKey) lastEnforced = '';
      return {status: 'confirmed', needed: false};
    }
    const conflictingPlaylist = current.playlist_ytm_id && current.playlist_ytm_id !== expected.playlist;
    if (conflictingPlaylist) return {status: 'different playlist playing', needed: false};
    if (document.querySelector('.ad-showing, .ad-interrupting')) return {status: 'ad playing', needed: false};
    const stuckOnEnded = (current.ended || current.paused) &&
      (target.endedVideoId ? current.video_id === target.endedVideoId : current.playlist_ytm_id === expected.playlist);
    const wrongNextOnPlaylist = current.playlist_ytm_id === expected.playlist &&
      current.video_id && !allowed.includes(current.video_id) && current.video_id !== target.endedVideoId;
    if (!stuckOnEnded && !wrongNextOnPlaylist) return {status: 'waiting', needed: false};
    const app = document.querySelector('ytmusic-app');
    if (lastEnforced === enforceKey) return {status: 'navigated', needed: true};
    if (!app?.polymerController) return {status: 'unavailable', needed: true};
    const url = '/watch?' + new URLSearchParams({v: target.videoId, list: expected.playlist, index: target.index});
    lastEnforced = enforceKey;
    app.dispatchEvent(new CustomEvent('yt-navigate', {bubbles: true, composed: true, detail: {endpoint: {
      watchEndpoint: {videoId: target.videoId, playlistId: expected.playlist, index: target.index},
      commandMetadata: {webCommandMetadata: {url}},
    }}}));
    return {status: 'navigated', needed: true};
  }

  document.addEventListener('ended', onEndedGuard, {capture: true, signal: lifetime.signal});
  // Manual Skip shares the saved boundary; automatic end-of-track advancement is
  // handled via playback_ended -> backend -> enforceNext.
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
      ids.every((id, index) => expectedMatchesId(index, id)) &&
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

  function endpointDiagnostic(current) {
    let endpoint = null;
    try { endpoint = currentEndpoint(); } catch (_) { return 'error'; }
    const watch = endpoint?.watchEndpoint;
    if (!watch) return 'missing';
    if (watch.videoId && watch.videoId !== current.video_id) return 'video-mismatch';
    if (watch.playlistId && expected && watch.playlistId !== expected.playlist) return 'playlist-mismatch';
    return watch.playlistId ? 'match' : 'no-playlist';
  }

  function snapshot() {
    const current = player(), native = nativePlayback();
    const slot = playbackSlot(current, native);
    return {
      observerVersion: VERSION,
      expected, player: current, native, switches: switches().map(switchInfo),
      savedIndex: slot ? slot.savedIndex : null,
      playback_synced: playbackMatches(),
      page_synced: pageMatches(),
      endpointState: endpointDiagnostic(current),
      refreshRequest: {attempts: refreshAttempts, error: refreshError},
      viewRefreshError,
      pageVideoIds: playlistRows().map(rowVideoId).filter(Boolean),
      sidebarLinkFound: !!expected && !!sidebarLink(expected.playlist),
    };
  }

  window.__tcRadioSession = {
    version: VERSION,
    dispose: () => lifetime.abort(),
    cancel() {
      // A local source has acquired playback. Old queue hints cannot own
      // a later ended event or attach themselves to another Music song.
      expected = advanceFrom = null;
      lastEnforced = "";
      retiredEnforce.clear();
      observedAliases.clear();
      return {ok: true};
    },
    inspect: () => {
      const report = snapshot();
      const {automixVideoIds, stateKeys, ...native} = report.native;
      report.native = {...native, automixCount: automixVideoIds?.length || 0};
      return report;
    },
    refresh,
    update(frame) {
      if (expected?.playlist && expected.playlist !== frame.playlist) {
        observedAliases.clear();
        lastEnforced = "";
        retiredEnforce.clear();
      }
      expected = {playlist: frame.playlist, videoIds: frame.videoIds,
        videoIdGroups: frame.videoIdGroups ?? null, seedPlayback: frame.seedPlayback};
      advanceFrom = frame.advanceFrom ?? null;
      const current = player();
      const native = nativePlayback();
      const enforce = frame.enforceNext ? enforceNextPlayback(frame.enforceNext, current, native) : {status: 'not requested', needed: false};
      const matching = current.playlist_ytm_id === frame.playlist || !!playbackSlot(current, native);
      const autoplay = matching ? autoplayOff() : "waiting for session playlist";
      const refreshed = enforce.needed ? "enforcing next song" : (frame.refresh ? refresh(frame.forceRefresh === true) : "not requested");
      // The native refresh and browse page have independent state. Wait for the
      // private native adoption before refreshing the visible playlist. This
      // execution state is never sent to the app as completion evidence.
      const viewRefresh = playbackMatches() ? refreshView() : "waiting for playback refresh";
      return {...snapshot(), ok: true, autoplay, refresh: refreshed, viewRefresh, enforce};
    },
  };
})();
