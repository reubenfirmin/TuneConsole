// Music is authoritative for the video actually playing. TuneConsole owns
// the intended order until it stops or replaces playback. Changing a list
// in Music does not transfer control. Use the playing video (including its
// known alternates) to find the successor in the backend queue. Inspect Up
// Next only to check what Music has loaded and repair drift independently.
// Ask Music to fetch the saved playlist; never supply playback items ourselves.
(() => {
  const VERSION = 42;
  if (window.__tcRadioSession?.version === VERSION) return;
  let expected = null;
  let advanceFrom = null;
  let pendingSkip = null;
  let pendingAdvance = null;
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

  function normalizePlaylistId(id) {
    return typeof id === 'string' ? id.replace(/^RDAMPL/, '').replace(/^VL/, '') : '';
  }

  function samePlaylist(a, b) {
    const na = normalizePlaylistId(a), nb = normalizePlaylistId(b);
    return !!na && na === nb;
  }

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

  function loadedQueue() {
    const queue = queueElement()?.queue || queueElement()?.polymerController?.queue;
    let state;
    try { state = queue?.store?.store?.getState?.()?.queue; } catch (_) {}
    return {queue, state};
  }

  function nativePlayback() {
    // This is the order Music has loaded, which can lag the saved queue.
    const {queue, state} = loadedQueue();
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

  function playerVideo() {
    return document.querySelector("#movie_player video") ||
      document.querySelector("ytmusic-player video") || document.querySelector("video");
  }

  function player() {
    let api = document.querySelector("#movie_player");
    if (typeof api?.getVideoData !== "function") api = document.querySelector("ytmusic-player")?.playerApi;
    const video = playerVideo();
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
      if (blocked || (error && (!videoId || !playlist))) {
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
    if (samePlaylist(current.playlist_ytm_id, queue.playlist)) return true;
    // When playback starts as a bare song before playlist creation completes,
    // handleQueueUpdateCommand attaches the saved playlist to ytmusic-player-queue
    // while #movie_player.getPlaylistId() can remain "". Accept native queue
    // ownership only when the player reports no conflicting playlist and the
    // loaded queue belongs exclusively to queue.playlist.
    return current.playlist_ytm_id === "" && !!native?.available &&
      samePlaylist(native.selectedItem?.playlist, queue.playlist) &&
      native.playlistIds.length > 0 &&
      native.playlistIds.every(id => samePlaylist(id, queue.playlist));
  }

  // Music supplies the sounding video. The backend supplies its successors.
  // A matching row can distinguish repeats or a Music counterpart, but a
  // missing or stale selection cannot override a unique playing recording.
  function playingIndex(current, slot) {
    if (!advanceFrom || !current.brand_known || current.brand_id !== advanceFrom.brandId ||
        !current.video_id) return null;
    const matches = expectedIndicesFor([current.video_id]);
    if (matches.length === 1) return matches[0];
    return slot?.savedIndex ?? null;
  }

  function launchedSeed(current) {
    const seed = expected.seedPlayback;
    if (!seed?.playbackId || current.video_id !== seed.videoId) return false;
    // The launch token belongs to the initial document, before Music rewrites its URL.
    const documentUrl = window.performance?.getEntriesByType?.('navigation')?.[0]?.name || location.href;
    return new URL(documentUrl).searchParams.get('tcPlayback') === seed.playbackId;
  }

  function refresh(forceRefresh = false) {
    const current = player();
    if (!expected) return "different playlist playing";
    const native = nativePlayback();
    const matchedPlaylist = playlistMatches(current, native);
    const slot = playbackSlot(current, native);
    const active = playingIndex(current, slot) !== null;
    const attachingSeed = !matchedPlaylist && !active && !current.paused && launchedSeed(current) &&
      expectedIndicesFor([current.video_id]).length === 1;
    if (!matchedPlaylist && !attachingSeed && !active) return "different playlist playing";
    const mismatch = playbackMismatch(current, native, slot);
    if (!mismatch) {
      // A later stale response can make this saved version diverge again.
      // A confirmed refresh ends its retry budget so that drift is repairable.
      lastRefresh = "";
      lastRefreshForced = false;
      refreshError = null;
      return "confirmed";
    }
    const app = document.querySelector("ytmusic-app")?.polymerController;
    let endpoint = null;
    try {
      endpoint = currentEndpoint(app);
    } catch (_) {}
    const watchEndpoint = endpoint?.watchEndpoint || null;
    const endpointPlaylist = watchEndpoint?.playlistId ?? '';
    const endpointVideo = watchEndpoint?.videoId || '';
    // Without an active account-bound queue, refresh only a matching playlist.
    if (!slot && !attachingSeed && !active) {
      const currentMatches = expectedIndicesFor([current.video_id]);
      const anchored = currentMatches.length === 1 &&
        (!native.playlistIds || native.playlistIds.every(id => samePlaylist(id, expected.playlist))) &&
        (native.selectedItem ? !current.paused && endpointVideo === current.video_id
          : samePlaylist(current.playlist_ytm_id, expected.playlist));
      if (!anchored) {
        if (!native.available) return "native queue unavailable";
        if (!currentMatches.length && !native.selectedItem?.counterparts?.includes(current.video_id)) {
          return "current song is not in saved playlist";
        }
        return "waiting for native slot match";
      }
    }
    if (typeof app?.handleQueueUpdateCommand !== "function") return "native playlist refresh unavailable";
    // An old endpoint can lag the player during a switch. Never reuse its
    // parameters for a different song or list.
    const hasEndpointConflict =
      (endpointVideo && endpointVideo !== current.video_id) ||
      (attachingSeed
        ? !samePlaylist(endpointPlaylist, current.playlist_ytm_id) && endpointPlaylist !== current.playlist_ytm_id
        : Boolean(endpointPlaylist) && !samePlaylist(endpointPlaylist, expected.playlist));
    if (hasEndpointConflict && !active) return "waiting for current playback endpoint";

    const key = JSON.stringify([expected, current.video_id, mismatch]);
    if (lastRefresh !== key) {
      lastRefresh = key;
      lastRefreshAt = 0;
      lastRefreshForced = false;
      refreshAttempts = 0;
      refreshError = null;
    }
    // Back off only while the same discrepancy persists. A newly published
    // playlist, a changed queue or an explicit reconciliation can retry now.
    const cooldownMs = lastRefreshForced ? 2000 : Math.min(60000, 8000 * 2 ** Math.max(0, refreshAttempts - 3));
    if (!forceRefresh && refreshAttempts && Date.now() - lastRefreshAt < cooldownMs) return "waiting for native playlist refresh";
    // The worker's retained-intent lifetime bounds this execution. Throttle
    // local fetches here, but keep trying within that lifetime if provider
    // membership becomes readable later; the app never polls or retries it.

    // A watch navigation to the current song only seeks/selects the old item.
    // Music's native fetch handler instead reads the saved playlist from /next
    // and reconciles its own playback items, retaining the selected item.
    // In this handler index selects a steering chip, so omit the track index.
    // No seek, play, pause, track array, or direct store mutation is involved.
    // Do not replay a stale occurrence handle or continuation parameters
    // when the selected row lags playback or the first fetch did not converge.
    const useFullEndpoint = slot && !refreshAttempts && !hasEndpointConflict && samePlaylist(watchEndpoint?.playlistId, expected.playlist);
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
        !samePlaylist(item?.playlist, queue.playlist) || !current.video_id) return null;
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
      const uniqueMatches = queue === expected && native.playlistIds.every(id => samePlaylist(id, queue.playlist))
        ? expectedIndicesFor([current.video_id], queue) : [];
      // A stale index cannot turn a different known song into an alias.
      if (uniqueMatches.length === 1 && !expectedIndicesFor([item.videoId], queue).length &&
          !native.videoIds.includes(current.video_id) &&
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
          !native.playlistIds.every(id => samePlaylist(id, queue.playlist))) return null;
      savedIndex = uniqueMatches[0];
    }
    return {savedIndex, loadedIndex};
  }

  function playbackMismatch(current, native, slot) {
    if (!expected) return "no saved queue";
    if (!native.available) return "native queue unavailable";
    if (!playlistMatches(current, native) ||
        native.playlistIds.some(id => !samePlaylist(id, expected.playlist))) return "different playlist";
    if (!slot) return "selected row";
    const {savedIndex, loadedIndex} = slot;
    const offset = savedIndex - loadedIndex;
    const difference = i => `native[${i}]=${native.videoIds[i] || '-'} saved[${offset + i}]=${expected.videoIds[offset + i] || '-'}`;
    const end = Math.max(native.videoIds.length, expected.videoIds.length - offset);
    for (let i = loadedIndex + 1; i < end; i++) {
      if (!slotMatches(native, i, offset + i)) return difference(i);
    }
    // Music may trim older played rows from the front of a long queue
    // (loadedIndex <= savedIndex), but extra or mismatched rows before the
    // current song mean unremoved tracks are still sitting in the native queue.
    if (offset < 0) return difference(0);
    for (let i = 0; i < loadedIndex; i++) {
      if (!slotMatches(native, i, offset + i)) return difference(i);
    }
    return "";
  }

  // Only Music-owned playback takes its destination from the loaded queue.
  // Require the selected row to describe the song actually playing.
  function loadedSuccessor(current) {
    const {state} = loadedQueue();
    const i = state?.selectedItemIndex;
    if (!Number.isSafeInteger(i) || i < 0 || !Array.isArray(state.items) ||
        !itemIds(state.items[i]).includes(current.video_id)) return;
    const selected = renderer(state.items[i])?.navigationEndpoint?.watchEndpoint;
    const next = renderer(state.items[i + 1])?.navigationEndpoint?.watchEndpoint;
    if (!next?.videoId || !next.playlistId || !samePlaylist(next.playlistId, selected?.playlistId) ||
        (current.playlist_ytm_id && !samePlaylist(current.playlist_ytm_id, next.playlistId))) return;
    if (next.index != null && (!Number.isSafeInteger(Number(next.index)) || Number(next.index) < 0)) return;
    const index = next.index != null ? Number(next.index) : undefined;
    return {...next, ...(index !== undefined ? {index} : {})};
  }

  function triggerBuiltInNext() {
    let api = document.querySelector('#movie_player');
    if (typeof api?.nextVideo !== 'function') api = document.querySelector('ytmusic-player')?.playerApi;
    if (typeof api?.nextVideo === 'function') {
      api.nextVideo();
      return true;
    }
    const btn = document.querySelector('ytmusic-player-bar .next-button');
    const inner = btn && (btn.querySelector('button') || btn);
    if (inner && !btn.disabled && !inner.disabled &&
        btn.getAttribute?.('aria-disabled') !== 'true' && inner.getAttribute?.('aria-disabled') !== 'true') {
      inner.click();
      return true;
    }
    return false;
  }

  function savedSuccessor(current, slot) {
    const from = playingIndex(current, slot);
    if (from === null) return {};
    if (advanceFrom.localAfter?.includes(from)) return {local: true};
    const index = from + 1, videoId = expected.videoIds[index];
    if (!advanceFrom.indices.includes(from) || !videoId) return {};
    return {from, target: {index, videoId, endedVideoId: current.video_id}};
  }

  // Music can select a row without changing the playing video. Keep the
  // backend's exact successor across routine queue publications and check it
  // on the existing player samples. Never retry by pressing a relative Next.
  function rememberAdvance(target, ended, sent = true) {
    if (!expected || !target) return;
    const now = Date.now();
    // A blocked natural end has issued no request yet. Start the retry
    // window only when Music can actually receive the first watch command.
    pendingAdvance = {target, ended, retryAt: sent ? now + 2000 : 0, expires: sent ? now + 15000 : null,
      playlist: expected.playlist, playbackId: expected.seedPlayback?.playbackId, brandId: advanceFrom.brandId};
  }

  // Monitor an already-requested ended or Next transition.
  // Never invent a transition from an unprompted song change.
  function checkAdvance(sample) {
    if (!pendingAdvance) return false;
    const {target, ended, retryAt, expires} = pendingAdvance;
    const now = Date.now();
    const current = player();
    const moved = current.video_id && current.video_id !== target.endedVideoId;
    const onTarget = expected && expectedMatchesId(target.index, current.video_id);
    const reached = onTarget && (!sample || (sample.outputReady && !sample.paused));
    // Adjacent occurrences of the same recording cannot be distinguished
    // by an unchanged video ID. Retrying could restart a successful repeat.
    if ((expires && now >= expires) || reached || (current.brand_known && current.brand_id !== pendingAdvance.brandId) ||
        (!ended && moved) || (ended && !moved && !current.ended && current.video_id && !current.paused) ||
        (!ended && current.paused && !current.ended)) {
      if (expected) retiredEnforce.add(transitionKey(target));
      pendingAdvance = null;
      return false;
    }
    if (onTarget) return false; // Loading or unplayable. Leave failure handling to the shared player.
    // Report actual output throughout recovery. Neither the open app nor its
    // background monitor should commit a later occurrence during this window.
    const correcting = !!(ended && moved && expected);
    if (correcting) pendingAdvance.expires ??= now + 15000;
    if (!expected || now < retryAt || !current.video_id || !current.brand_known ||
        document.querySelector('.ad-showing, .ad-interrupting')) return correcting;
    if (!moved) {
      const next = savedSuccessor(current, playbackSlot(current, nativePlayback())).target;
      if (!next || transitionKey(next) !== transitionKey(target)) {
        pendingAdvance = null;
        return false;
      }
    }
    // A stale playlist index can point straight back at the wrong video.
    // Request the recording by ID alone within this list when unambiguous.
    navigateNext(target, true, correcting && expectedIndicesFor([target.videoId]).length === 1);
    return correcting;
  }

  function nativeNext() {
    if (!expected || !advanceFrom || document.querySelector('.ad-showing, .ad-interrupting')) return;
    pendingAdvance = null;
    const current = player();
    rememberAdvance(savedSuccessor(current, playbackSlot(current, nativePlayback())).target, false);
  }

  function manualNext(event) {
    const detail = event.detail || {};
    const reply = status => window.dispatchEvent(new CustomEvent('tc-next-result', {
      detail: {intentId: detail.intentId, status},
    }));
    const current = player();
    if (!current.video_id || document.querySelector('.ad-showing, .ad-interrupting')) return;
    const hasBackendTarget = Boolean(detail.targetVideoId && detail.targetPlaylist);
    const retry = detail.intentId && pendingSkip?.id === detail.intentId ? pendingSkip : null;
    // A worker retry that started with a backend queue must wait for that
    // queue to return. It must never fall back to Music's loaded successor.
    if (!expected && !hasBackendTarget && (pendingAdvance || (retry?.owned && retry.scope))) return;
    let target, local;
    if (hasBackendTarget) {
      target = {
        videoId: detail.targetVideoId,
        playlistId: detail.targetPlaylist,
        index: Number.isSafeInteger(detail.targetIndex) ? detail.targetIndex : undefined,
        endedVideoId: current.video_id,
        videoIds: Array.isArray(detail.videoIds) ? detail.videoIds : null,
        videoIdGroups: Array.isArray(detail.videoIdGroups) ? detail.videoIdGroups : null,
      };
      local = false;
    } else {
      ({target, local} = expected
        ? savedSuccessor(current, playbackSlot(current, nativePlayback()))
        : {target: loadedSuccessor(current)});
    }
    // The worker retries a temporarily unavailable controller with the same
    // intent ID. Never let that request select a replacement queue or song.
    const scope = JSON.stringify([expected?.playlist ?? detail.targetPlaylist, expected?.seedPlayback?.playbackId,
      current.brand_id, current.video_id]);
    const destination = target && JSON.stringify([target.playlistId, target.index, target.videoId]);
    if ((detail.videoId && current.video_id !== detail.videoId) ||
        (retry && retry.scope !== scope) || (retry?.destination && retry.destination !== destination)) {
      reply('stale');
      return;
    }
    if (!local) {
      if (pendingAdvance?.ended) pendingAdvance = null;
      pendingSkip = {id: detail.intentId, scope, destination, owned: !!(expected || hasBackendTarget)};
      if (!target) {
        if (!expected && !hasBackendTarget) {
          const native = nativePlayback();
          const atLoadedEnd = native.available && native.playlistIds?.length > 0 &&
            Number.isSafeInteger(native.selectedIndex) && native.selectedIndex >= native.videoIds.length - 1;
          if (!atLoadedEnd && triggerBuiltInNext()) {
            pendingSkip = null;
            reply('accepted');
            return;
          }
        }
        return;
      }
      if (!pendingAdvance || (pendingAdvance.expires && Date.now() >= pendingAdvance.expires) ||
          transitionKey(target) !== transitionKey(pendingAdvance.target)) {
        if (navigateNext(target, true).status !== 'navigated') return;
        rememberAdvance(target, false);
      }
    }
    pendingSkip = null;
    reply('accepted');
  }

  function pauseManualAdvance(event) {
    const video = event.target;
    if (!video.paused || video.ended || video !== playerVideo()) return;
    // Music's own Pause never passes through the app command handler. Retire
    // both a delivered skip and a worker retry still waiting for navigation.
    // Keep its ID so even a quick Play cannot revive that old request.
    if (pendingSkip) pendingSkip.scope = '';
    if (!pendingAdvance?.ended || (video.readyState >= 2 &&
        player().video_id !== pendingAdvance.target.endedVideoId)) pendingAdvance = null;
  }

  function advanceSaved(event) {
    const video = playerVideo();
    if (!expected || !advanceFrom || !video || !video.ended || event.target !== video ||
        document.querySelector('.ad-showing, .ad-interrupting')) return;
    const current = player(), native = nativePlayback();
    const slot = playbackSlot(current, native);
    const {from, target, local} = savedSuccessor(current, slot);
    if (!target && !local) return;
    // Leave Music's normal transition alone when it already leads to this song.
    if (target && slot?.savedIndex === from && slotMatches(native, slot.loadedIndex + 1, target.index)) return;
    try { window.__tcNowPoller?.onEnded?.(event); } catch (_) {}
    // The app handles transitions to local files after pausing all Music tabs.
    if (target) {
      rememberAdvance(target, true, navigateNext(target, true).status === 'navigated');
    }
    event.preventDefault?.();
    event.stopImmediatePropagation();
  }

  function transitionKey(target) {
    const playlist = normalizePlaylistId(expected?.playlist ?? target.playlistId ?? '');
    return `${playlist}:${target.index}:${target.videoId}:${target.endedVideoId || ''}`;
  }

  // The backend can send a recovery request after Music or the extension
  // already advanced. Retire late requests without restarting the song.
  function enforceNextPlayback(target, current, native) {
    if (!target || !expected || !target.videoId) return {status: 'not requested', needed: false};
    const enforceKey = transitionKey(target);
    if (retiredEnforce.has(enforceKey)) return {status: 'confirmed', needed: false};
    const targetIds = expectedIdsAt(target.index);
    const allowed = targetIds.length ? targetIds : [target.videoId];
    const active = playingIndex(current, null) !== null;
    if (!active && current.playlist_ytm_id && !samePlaylist(current.playlist_ytm_id, expected.playlist))
      return {status: 'different playlist playing', needed: false};
    const onPlaylist = active || playlistMatches(current, native);
    const onTarget = allowed.includes(current.video_id) && !current.ended && onPlaylist;
    // A late backend request must not rewind a completed transition. During
    // an active natural advance only the intended recording confirms success.
    const pastTarget = onPlaylist && current.video_id &&
      expectedIndicesFor([current.video_id]).some(i => i > target.index);
    const recovering = pendingAdvance?.ended && transitionKey(pendingAdvance.target) === enforceKey;
    if (recovering && onTarget && current.paused) return {status: 'waiting', needed: false};
    if (onTarget || (pastTarget && !recovering)) {
      if (recovering) {
        pendingAdvance = null;
      }
      retiredEnforce.add(enforceKey);
      if (lastEnforced === enforceKey) lastEnforced = '';
      return {status: 'confirmed', needed: false};
    }
    if (document.querySelector('.ad-showing, .ad-interrupting')) return {status: 'ad playing', needed: false};
    if (recovering && pendingAdvance.expires) return {status: 'navigated', needed: true};
    const stuckOnEnded = (current.ended || current.paused) &&
      (target.endedVideoId ? current.video_id === target.endedVideoId : samePlaylist(current.playlist_ytm_id, expected.playlist));
    const wrongNextOnPlaylist = samePlaylist(current.playlist_ytm_id, expected.playlist) &&
      current.video_id && !allowed.includes(current.video_id) && current.video_id !== target.endedVideoId;
    if (!stuckOnEnded && !wrongNextOnPlaylist) return {status: 'waiting', needed: false};
    return navigateNext(target, false);
  }

  function loadedTargetEndpoint(target, playlistId) {
    const {state} = loadedQueue();
    if (!Array.isArray(state?.items)) return null;
    const allowed = new Set([target.videoId]);
    if (Number.isSafeInteger(target.index)) {
      for (const id of expectedIdsAt(target.index)) allowed.add(id);
      if (Array.isArray(target.videoIdGroups?.[target.index])) {
        for (const id of target.videoIdGroups[target.index]) allowed.add(id);
      }
    }
    const matches = item => {
      const watch = renderer(item)?.navigationEndpoint?.watchEndpoint;
      return watch && allowed.has(watch.videoId) && samePlaylist(watch.playlistId, playlistId) ? watch : null;
    };
    const nextIdx = Number.isSafeInteger(state.selectedItemIndex) ? state.selectedItemIndex + 1 : -1;
    const adjacent = nextIdx >= 0 ? matches(state.items[nextIdx]) : null;
    if (adjacent) return adjacent;
    if (Number.isSafeInteger(target.index)) {
      for (const item of state.items) {
        const watch = matches(item);
        if (watch && Number(watch.index) === target.index) return watch;
      }
    }
    const candidates = state.items.map(matches).filter(Boolean);
    return candidates.length === 1 ? candidates[0] : null;
  }

  function navigateNext(target, direct, omitIndex = false) {
    const enforceKey = expected ? transitionKey(target) : '';
    // A deliberate replay creates a fresh transition. A delayed request
    // for the same end must never send a second watch command.
    if (direct) retiredEnforce.delete(enforceKey);
    else if (lastEnforced === enforceKey) return {status: 'navigated', needed: true};
    const app = document.querySelector('ytmusic-app');
    if (!app?.polymerController) return {status: 'unavailable', needed: true};
    const {videoId} = target;
    let index = target.index;
    const playlistId = expected?.playlist ?? target.playlistId;
    const loadedWatch = loadedTargetEndpoint(target, playlistId);
    const hasLoadedHandles = Boolean(loadedWatch?.playlistSetVideoId || loadedWatch?.params);
    if (hasLoadedHandles && !omitIndex) {
      if (loadedWatch.index != null && Number.isSafeInteger(Number(loadedWatch.index)) && Number(loadedWatch.index) >= 0) {
        index = Number(loadedWatch.index);
      }
    } else if (!omitIndex && Number.isSafeInteger(index) && index >= 0) {
      const current = player();
      const native = nativePlayback();
      const list = expected?.videoIds || target.videoIds;
      const uniqueTarget = Array.isArray(list) ? list.filter(id => id === videoId).length === 1 : true;
      if (native.available && current.video_id && current.video_id !== videoId &&
          nativeIdsAt(native, index).includes(current.video_id) &&
          !nativeIdsAt(native, index).includes(videoId) && uniqueTarget) {
        omitIndex = true;
      }
    }
    const validIndex = !omitIndex && Number.isSafeInteger(index) && index >= 0;
    const position = validIndex ? {index} : {};
    const extra = hasLoadedHandles && !omitIndex ? {
      ...(loadedWatch.playlistSetVideoId ? {playlistSetVideoId: loadedWatch.playlistSetVideoId} : {}),
      ...(loadedWatch.params ? {params: loadedWatch.params} : {}),
    } : {};
    const url = '/watch?' + new URLSearchParams({v: videoId, list: playlistId, ...position});
    lastEnforced = enforceKey;
    if (pendingAdvance && transitionKey(pendingAdvance.target) === enforceKey) {
      pendingAdvance.retryAt = Date.now() + 2000;
      pendingAdvance.expires ??= Date.now() + 15000;
    }
    app.dispatchEvent(new CustomEvent('yt-navigate', {bubbles: true, composed: true, detail: {endpoint: {
      watchEndpoint: {videoId, playlistId, ...position, ...extra},
      commandMetadata: {webCommandMetadata: {url}},
    }}}));
    return {status: 'navigated', needed: true};
  }

  document.addEventListener('ended', advanceSaved, {capture: true, signal: lifetime.signal});
  document.addEventListener('pause', pauseManualAdvance, {capture: true, signal: lifetime.signal});
  window.addEventListener('tc-next', manualNext, {signal: lifetime.signal});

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
      rows.every(el => samePlaylist(rowEndpoint(el)?.watchEndpoint?.playlistId, expected.playlist));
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
    if (watch.playlistId && expected && !samePlaylist(watch.playlistId, expected.playlist)) return 'playlist-mismatch';
    return watch.playlistId ? 'match' : 'no-playlist';
  }

  function snapshot() {
    const current = player(), native = nativePlayback();
    const slot = playbackSlot(current, native);
    const mismatch = playbackMismatch(current, native, slot);
    return {
      observerVersion: VERSION,
      expected, player: current, native, switches: switches().map(switchInfo),
      savedIndex: slot ? slot.savedIndex : null,
      playback_synced: !mismatch, mismatch,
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
    checkAdvance,
    nativeNext,
    dispose: () => lifetime.abort(),
    cancel({disconnected = false} = {}) {
      // Both Stop and disconnect release the queue. Only a temporary outage
      // can leave a manual skip waiting in this document. Never drive Music
      // offline or use its selected row as evidence that the skip worked.
      if (pendingSkip && !disconnected) pendingSkip.scope = '';
      if (!disconnected || pendingAdvance?.ended || pendingAdvance?.expires <= Date.now()) {
        pendingAdvance = null;
      } else if (expected && pendingAdvance) {
        // Match the worker's two-minute Next lifetime across a backend restart.
        pendingAdvance.expires = Date.now() + 120000;
      }
      expected = advanceFrom = null;
      lastRefresh = lastViewRefresh = '';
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
      if (expected?.playlist && (!samePlaylist(expected.playlist, frame.playlist) ||
          expected.seedPlayback?.playbackId !== frame.seedPlayback?.playbackId)) {
        observedAliases.clear();
        lastEnforced = "";
        retiredEnforce.clear();
      }
      if (pendingAdvance && (!samePlaylist(pendingAdvance.playlist, frame.playlist) ||
          pendingAdvance.playbackId !== frame.seedPlayback?.playbackId ||
          pendingAdvance.brandId !== frame.advanceFrom?.brandId ||
          (pendingAdvance.ended && !frame.advanceFrom?.indices.includes(pendingAdvance.target.index - 1)) ||
          frame.videoIds[pendingAdvance.target.index] !== pendingAdvance.target.videoId)) pendingAdvance = null;
      const rejoin = !expected && pendingAdvance;
      expected = {playlist: frame.playlist, videoIds: frame.videoIds,
        videoIdGroups: frame.videoIdGroups ?? null, seedPlayback: frame.seedPlayback};
      advanceFrom = frame.advanceFrom ?? null;
      if (rejoin) {
        rejoin.expires = Math.min(rejoin.expires, Date.now() + 15000);
        checkAdvance();
      }
      const current = player();
      const native = nativePlayback();
      const enforce = frame.enforceNext ? enforceNextPlayback(frame.enforceNext, current, native) : {status: 'not requested', needed: false};
      const matching = samePlaylist(current.playlist_ytm_id, frame.playlist) || !!playbackSlot(current, native);
      const autoplay = matching ? autoplayOff() : "waiting for session playlist";
      const refreshed = enforce.needed ? "enforcing next song" : (frame.refresh ? refresh(frame.forceRefresh === true) : "not requested");
      // The native refresh and browse page have independent state. Wait for the
      // private native adoption before refreshing the visible playlist. This
      // execution state is never sent to the app as completion evidence.
      const result = snapshot();
      const viewRefresh = result.playback_synced ? refreshView() : "waiting for playback refresh";
      return {...result, viewRefreshError, ok: true, autoplay, refresh: refreshed, viewRefresh, enforce};
    },
  };
})();
