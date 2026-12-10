// Content script: runs inside the music.youtube.com page (isolated world). Two jobs:
//  1. Perform authenticated youtubei fetches for the service worker, so the traffic shows up in the
//     page's own DevTools Network tab (not hidden in the service worker).
//  2. Watch what is playing and report track changes to the backend (via the service worker).
// Guarded so being injected more than once (declared plus on-demand) does not double-register.

(() => {
  const SENSOR_VERSION = 4;
  const MIN_SENSOR_REVISION = 8;
  const RECEIVER_REVISION = 33;
  const targetOrigin = typeof location !== "undefined" && location.origin ? location.origin : "https://music.youtube.com";
  const previous = window.__tcBridgeLoaded;
  if (Number.isSafeInteger(previous?.revision) && previous.revision >= RECEIVER_REVISION && !previous.stopped) return;
  // A legacy boolean guard owns anonymous listeners that cannot be removed safely. Let the
  // worker keep playback connected while withholding unsupported native rating commands.
  if (previous && typeof previous.stop !== "function") return;
  if (previous) previous.stop();
  // A Music SPA route change must not relabel an event from this document.
  const navigationUrl = window.performance?.getEntriesByType("navigation")[0]?.name || globalThis.location?.href;
  const playbackId = /[?&]tcPlayback=([0-9a-f]{32})(?:[&#]|$)/.exec(navigationUrl)?.[1];
  const cleanups = [];
  const receiver = window.__tcBridgeLoaded = {revision: RECEIVER_REVISION, stopped: false,
    documentToken: previous?.documentToken || `${Date.now()}-${Math.random().toString(36).slice(2)}`,
    nextIntent: previous?.nextIntent || null,
    seekIntent: previous?.seekIntent || null,
    get checkingPlaybackAudio() { return !!stopPlaybackMeter; },
    stop() {
      if (receiver.stopped) return;
      receiver.stopped = true;
      ratingCommandSerial += 1;
      playbackCommandSerial += 1;
      stopPlaybackMeter?.();
      cleanups.forEach(cleanup => cleanup());
      for (const finish of sensorProbes.values()) finish(null);
    }};
  let mainFrameAt = null;
  let mainRevision = null;
  let sensorProbeSerial = 0;
  let ratingCommandSerial = 0;
  let playbackCommandSerial = 0;
  let resumeAttempt = null;
  let stopPlaybackMeter = null;
  let activeRatingId = null;
  const sensorProbes = new Map();
  const nativeVideo = () => document.querySelector("#movie_player video") ||
    document.querySelector("ytmusic-player video") || document.querySelector("video");
  const matchesPlayback = (snapshot, before) => snapshot?.videoId === before.videoId &&
    snapshot.playlist === before.playlist && snapshot.brandId === before.brandId &&
    (!before.queueItem || (snapshot.queueItem?.videoId === before.queueItem.videoId &&
      snapshot.queueItem?.index === before.queueItem.index));
  const matchesResumeMedia = ({video, source, sourceObject}) =>
    nativeVideo() === video && (!source || video.currentSrc === source) && video.srcObject === sourceObject;
  const unverifiedResume = videoId => resumeAttempt && resumeAttempt.before.videoId === videoId && !resumeAttempt.confirmed;

  const openPlaybackMeter = video => {
    let stream, context, borrowed, stopped = false;
    const stop = () => {
      if (stopped) return;
      stopped = true;
      if (!borrowed) stream?.getTracks().forEach(track => track.stop());
      if (context) void context.close().catch(() => {});
    };
    try {
      if (video.mediaKeys) return null;
      borrowed = window.__tcAudioCapture?.recordingStream?.(video);
      stream = borrowed || video.captureStream();
      const track = stream.getAudioTracks()[0];
      if (!borrowed) {
        stream.getTracks().filter(item => item !== track).forEach(item => item.stop());
        stream.addEventListener("addtrack", event => { if (stopped || event.track !== track) event.track.stop(); });
      }
      if (!track) { stop(); return null; }
      // Observe a copy of the selected element, leaving its audible output alone.
      // Split channels before measuring so stereo phase cancellation cannot hide sound.
      context = new AudioContext({sinkId: {type: "none"}});
      const source = context.createMediaStreamSource(new MediaStream([track]));
      const channels = context.createChannelSplitter();
      const sink = context.createGain();
      sink.gain.value = 0;
      sink.connect(context.destination);
      source.connect(channels);
      const meters = Array.from({length: channels.numberOfOutputs}, (_, index) => {
        const meter = context.createAnalyser();
        channels.connect(meter, index);
        meter.connect(sink);
        return meter;
      });
      const samples = new Float32Array(meters[0].fftSize);
      return {stop, hasSignal() {
        if (stopped || context.state !== "running" || track.muted || track.readyState !== "live") return false;
        return meters.some(meter => {
          meter.getFloatTimeDomainData(samples);
          let low = Infinity, high = -Infinity;
          for (const value of samples) {
            low = Math.min(low, value);
            high = Math.max(high, value);
            if (high - low > .0002) return true;
          }
          return false;
        });
      }};
    } catch (e) {
      stop();
      return null;
    }
  };

  const isAllowed = (u) => {
    try {
      const x = new URL(u);
      return x.origin === "https://music.youtube.com" && !x.username && !x.password && !x.hash &&
        x.pathname.startsWith("/youtubei/v1/") && !/%|\\/.test(x.pathname);
    } catch (e) {
      return false;
    }
  };

  // Does this tab's current URL point at the given playlist? Either the watch page's querystring
  // (?list=<id>, browsing a track within the playlist) or the playlist's own browse page
  // (/browse/VL<id>) count as "looking at this playlist".
  const playlistMatches = (playlist) => {
    if (!playlist) return false;
    try {
      const u = new URL(location.href);
      if (u.searchParams.get("list") === playlist) return true;
      return u.pathname.includes("browse/VL" + playlist);
    } catch (e) {
      return false;
    }
  };

  let pendingPlaylistRefresh = null;
  const reconcilePlaylistRefresh = () => {
    if (!pendingPlaylistRefresh) return;
    try {
      if (!playlistMatches(pendingPlaylistRefresh)) {
        // A different SPA view must not be reloaded by an edit to the previous playlist.
        pendingPlaylistRefresh = null;
        return;
      }
      const video = nativeVideo();
      if (video && !video.paused && !video.ended) return;
      location.reload();
      pendingPlaylistRefresh = null;
    } catch (e) {} // Keep the request if a transient failure prevented the reload.
  };

  // Read/drive YouTube Music's own like/dislike control in the player bar, so rating the current
  // track goes through YTM exactly as a manual click would (no videoId juggling).
  const likeRenderer = () => document.querySelector("ytmusic-player-bar ytmusic-like-button-renderer");
  const readLikeStatus = () => {
    const r = likeRenderer();
    if (!r) return "";
    const s = r.getAttribute("like-status");
    if (s) return s; // LIKE | DISLIKE | INDIFFERENT
    const like = r.querySelector("#button-shape-like button");
    const dislike = r.querySelector("#button-shape-dislike button");
    if (like && like.getAttribute("aria-pressed") === "true") return "LIKE";
    if (dislike && dislike.getAttribute("aria-pressed") === "true") return "DISLIKE";
    return like?.getAttribute("aria-pressed") === "false" &&
      dislike?.getAttribute("aria-pressed") === "false" ? "INDIFFERENT" : "";
  };
  const clickRate = (action, videoId, snapshot, desiredStatus) => {
    const bar = domNowPlaying();
    const controlId = snapshot?.playerBar?.ratingVideoId ?? snapshot?.playerBar?.videoId;
    // A native button click only needs a fresh, matching player/control identity.
    // Recording credits are not needed here; the command handler checks the expected account.
    // History ingestion keeps its own stricter metadata checks.
    if (!["like", "dislike"].includes(action) || !videoId) return {ok: false, error: "Invalid rating command"};
    if (!snapshot?.videoId) {
      return {ok: false, retryable: true, error: "Player identity is loading"};
    }
    if (snapshot.videoId !== videoId) return {ok: false, error: "The playing song changed"};
    if (controlId !== videoId || !snapshot.playerBar.likeStatus ||
        (bar?.videoId && bar.videoId !== videoId)) {
      const error = `Rating identity mismatch: requested=${videoId || ''}, player=${snapshot?.videoId || ''}, ` +
        `control=${controlId || ''}, dom=${bar?.videoId || ''}, probe=${!!snapshot}`;
      // No click was sent. The worker can reconcile this desired state once bindings settle.
      return {ok: false, retryable: true, error};
    }
    const r = likeRenderer();
    if (!r) return {ok: false, retryable: true, error: "Player rating control is unavailable"};
    const current = readLikeStatus() || snapshot.playerBar.likeStatus;
    if (desiredStatus === current) return {ok: true};
    const buttonAction = desiredStatus === 'LIKE' ? 'like' : desiredStatus === 'DISLIKE' ? 'dislike' :
      desiredStatus === 'INDIFFERENT' ? (current === 'LIKE' ? 'like' : 'dislike') : action;
    const id = buttonAction === "like" ? "#button-shape-like" : "#button-shape-dislike";
    const btn = r.querySelector(id + " button") || r.querySelector(id);
    if (!btn || btn.disabled || btn.getAttribute("aria-disabled") === "true") {
      return {ok: false, retryable: true, error: "Player rating button is unavailable"};
    }
    btn.click();
    return {ok: true};
  };

  // Drive YouTube Music's own play/pause control in the player bar, same shape as clickRate.
  const clickPlayPause = () => {
    const btn = document.querySelector("ytmusic-player-bar #play-pause-button");
    const inner = btn && (btn.querySelector("button") || btn);
    if (!inner || btn.disabled || inner.disabled ||
        btn.getAttribute?.("aria-disabled") === "true" || inner.getAttribute?.("aria-disabled") === "true") {
      return {ok: false, error: "The YouTube Music play/pause button is unavailable. Open YouTube Music and try again."};
    }
    inner.click();
    return {ok: true};
  };

  const clickNext = (videoId, snapshot, ratingAdvance = false) => {
    if (!videoId || !snapshot || snapshot.videoId !== videoId) {
      return {ok: false, error: "The playing song changed. Try again."};
    }
    if (snapshot.brandKnown === true) {
      try {
        chrome.runtime.sendMessage({type: "pevent", kind: "next", videoId,
          position: snapshot.position, duration: snapshot.duration, playlist: snapshot.playlist || "",
          brandId: snapshot.brandId || "", brandKnown: true, ratingAdvance});
      } catch (e) {}
    }
    // MAIN can accept this Skip while a saved queue refresh is still pending,
    // including when Music's own 1-song queue has its Next button disabled.
    if (!window.dispatchEvent(new CustomEvent('tc-next', {cancelable: true}))) {
      return {ok: true};
    }
    const control = document.querySelector("ytmusic-player-bar .next-button");
    const button = control && (control.querySelector("button") || control);
    if (!button || control.disabled || button.disabled ||
        control.getAttribute("aria-disabled") === "true" || button.getAttribute("aria-disabled") === "true") {
      return {ok: false, error: "The player has no next song available."};
    }
    button.click();
    return {ok: true};
  };

  const probePlayer = (callback) => {
    if (receiver.stopped) { callback(null); return; }
    const id = ++sensorProbeSerial;
    const finish = (snapshot) => {
      if (!sensorProbes.has(id)) return;
      sensorProbes.delete(id);
      clearTimeout(timer);
      callback(snapshot);
    };
    const timer = setTimeout(() => finish(null), 1250);
    sensorProbes.set(id, finish);
    try { window.postMessage({__tcSensorProbe: {version: SENSOR_VERSION, id}}, targetOrigin); }
    catch (e) { finish(null); }
  };

  const retainedCommand = (slot, msg, reply) => {
    const id = typeof msg.intentId === 'string' && msg.intentId.length <= 128 ? msg.intentId : null;
    if (!id) return {finish: reply, retry() {}};
    const previous = receiver[slot];
    if (previous?.id === id) {
      if (previous.result) reply(previous.result);
      else previous.replies.push(reply);
      return null;
    }
    const job = receiver[slot] = {id, replies: [reply], result: null};
    return {
      finish(result) { job.result = result; job.replies.splice(0).forEach(send => send(result)); },
      retry() { if (receiver[slot] === job) receiver[slot] = null; },
    };
  };

  const controlPlayback = async (msg, nativeStart = null) => {
    const serial = ++playbackCommandSerial;
    stopPlaybackMeter?.();
    const current = () => !receiver.stopped && serial === playbackCommandSerial;
    const sample = () => new Promise(resolve => probePlayer(resolve));
    const action = msg.action || "toggle";
    if (!["toggle", "play", "pause", "seek"].includes(action)) return {ok: false, error: "Invalid playback action"};
    const before = msg.videoId || msg.resumeOnly ? await sample() : null;
    const matches = snapshot => snapshot?.videoId === msg.videoId &&
      (msg.brandId === undefined || snapshot.brandKnown === true && snapshot.brandId === msg.brandId) &&
      (!msg.playlist || snapshot.playlist === msg.playlist) &&
      (msg.queueIndex === undefined || snapshot.queueItem?.index === msg.queueIndex);
    if ((msg.videoId || msg.resumeOnly) && (!msg.videoId || !matches(before)))
      return {ok: false, stale: !!before?.videoId && before.brandKnown === true,
        error: "The playing song changed. Try again."};
    const needsAudio = action === "play" && !!msg.videoId;
    if (needsAudio && before.bindingConflict)
      return {ok: false, error: "The native queue and media do not match"};
    if (!current()) return {ok: false, error: "Playback command was superseded"};
    const video = nativeVideo();
    if (!video) return {ok: false, error: "No YouTube Music player is available"};
    if (action === 'seek') {
      if (!msg.videoId || !Number.isFinite(msg.position) || msg.position < 0 ||
          !Number.isFinite(video.duration) || before.bindingConflict) return {ok: false};
      const target = Math.min(msg.position, video.duration);
      video.currentTime = target;
      const deadline = performance.now() + 2000;
      while (current() && nativeVideo() === video && performance.now() < deadline) {
        const snapshot = await sample();
        if (!current() || !matches(snapshot) || !matchesPlayback(snapshot, before)) return {ok: false, attempted: true};
        if (!video.seeking && Math.abs(video.currentTime - target) < 1)
          return {ok: true, attempted: true, videoId: msg.videoId, position: video.currentTime};
        await new Promise(resolve => setTimeout(resolve, 25));
      }
      return {ok: false, attempted: true};
    }
    if (nativeStart && (video !== nativeStart || video.paused))
      return {ok: false, error: "Native playback did not continue"};
    const paused = action === "pause" || (action === "toggle" && !video.paused);
    const position = video.currentTime;
    const attempt = needsAudio ? {before, video, source: video.currentSrc, sourceObject: video.srcObject,
      checking: true, interrupted: false, confirmed: false} : null;
    if (attempt && (video.paused || unverifiedResume(before.videoId))) resumeAttempt = attempt;
    const interruptionEvents = ["pause", "ended", "seeking", "emptied", "encrypted"];
    let meter = null;
    const closeMeter = () => {
      meter?.stop();
      if (stopPlaybackMeter === closeMeter) stopPlaybackMeter = null;
    };
    const interrupt = () => { attempt.interrupted = true; closeMeter(); };
    const ready = () => !video.ended && !video.seeking && video.readyState >= 2 &&
      video.currentTime > position + .05;
    const hasOutput = () => ready() && !video.paused && !video.muted && video.volume > 0 && !video.mediaKeys;
    if (attempt) interruptionEvents.forEach(event => video.addEventListener(event, interrupt));
    try {
      if (video.paused !== paused) {
        const clicked = clickPlayPause();
        if (!clicked.ok) return clicked;
      }
      const deadline = performance.now() + 2000;
      const stillCurrent = () => current() && nativeVideo() === video &&
        (!attempt || (!attempt.interrupted && matchesResumeMedia(attempt))) && performance.now() < deadline;
      while (stillCurrent()) {
        if (attempt && hasOutput() && !meter) {
          attempt.source = video.currentSrc;
          meter = openPlaybackMeter(video);
          if (!meter) break;
          stopPlaybackMeter = closeMeter;
        }
        if (video.paused === paused && (paused || ready()) && (!attempt || hasOutput() && meter?.hasSignal())) {
          const snapshot = msg.videoId ? await sample() : null;
          if (!stillCurrent() || video.paused !== paused) break;
          if (msg.videoId && (!matches(snapshot) || (attempt && !matchesPlayback(snapshot, before)))) {
            return {ok: false, error: "The playing song changed. Try again."};
          }
          if (!attempt) return {ok: true, paused, videoId: msg.videoId || snapshot?.videoId || ""};
          if (!snapshot.bindingConflict && snapshot.videoVerified && !snapshot.paused &&
              (!Number.isFinite(before.position) || snapshot.position > before.position + .05)) {
            const output = await chrome.runtime.sendMessage({type: "native-playback-output"});
            if (!stillCurrent() || !hasOutput() || output?.unmuted !== true) break;
            closeMeter();
            attempt.confirmed = true;
            report(snapshot);
            return {ok: true, paused, videoId: msg.videoId};
          }
        }
        await new Promise(resolve => setTimeout(resolve, 50));
      }
    } finally {
      if (attempt) {
        attempt.checking = false;
        interruptionEvents.forEach(event => video.removeEventListener(event, interrupt));
      }
      closeMeter();
    }
    return {ok: false, error: paused ? "Pause was not confirmed. Open YouTube Music and try again." :
      "Playback was not confirmed. Check YouTube Music before trying again."};
  };

  const onNativePlay = event => {
    const failed = resumeAttempt;
    const video = nativeVideo();
    if (!event.isTrusted || event.target !== video || !failed || failed.confirmed ||
        (failed.checking && !failed.interrupted)) return;
    // A new start on the provider can recover a failed card action. Check the
    // selected media again before releasing credit, without clicking the player.
    void controlPlayback({action: "play", videoId: failed.before.videoId}, video).catch(() => {});
  };
  document.addEventListener("play", onNativePlay, true);
  cleanups.push(() => document.removeEventListener("play", onNativePlay, true));

  const confirmNext = (videoId, sendResponse, deadline = Date.now() + 2500, before = null) => {
    probePlayer(current => {
      if (current?.videoId && (current.videoId !== videoId || before &&
          (current.playlist !== before.playlist || current.queueItem?.index !== before.queueItem?.index))) {
        sendResponse({ok: true});
      } else if (Date.now() >= deadline) {
        sendResponse({ok: false, error: "The native skip did not advance playback."});
      } else {
        setTimeout(() => confirmNext(videoId, sendResponse, deadline, before), 100);
      }
    });
  };

  const confirmRating = (videoId, desiredStatus, sendResponse, deadline = Date.now() + 2000) => {
    probePlayer(current => {
      if (current?.videoId && current.videoId !== videoId) {
        sendResponse({ok: true, advanced: true});
      } else if ((current?.playerBar?.ratingVideoId ?? current?.playerBar?.videoId) === videoId &&
                 current.playerBar.likeStatus === desiredStatus) {
        sendResponse({ok: true});
      } else if (Date.now() >= deadline) {
        sendResponse({ok: false, error: "YouTube Music hasn’t confirmed its selected thumb yet."});
      } else {
        setTimeout(() => confirmRating(videoId, desiredStatus, sendResponse, deadline), 100);
      }
    });
  };

  const skipAfterDislike = (videoId, sendResponse, deadline = Date.now() + 2000, playlist = undefined, queueIndex = undefined) => {
    probePlayer(current => {
      try {
        if (current?.videoId && (current.videoId !== videoId ||
            (playlist !== undefined && current.playlist !== playlist) ||
            (queueIndex !== undefined && current.queueItem?.index !== queueIndex))) {
          sendResponse({ok: true, advanced: true});
        } else if ((current?.playerBar?.ratingVideoId ?? current?.playerBar?.videoId) === videoId &&
                   current.playerBar.likeStatus === "DISLIKE") {
          const result = clickNext(videoId, current, true);
          if (result.ok) confirmNext(videoId, sendResponse, Date.now() + 2500, current);
          else sendResponse(result);
        } else if (!current || Date.now() >= deadline) {
          sendResponse({ok: false, error: "The player hasn’t confirmed its thumbs-down. Please try Next."});
        } else {
          setTimeout(() => skipAfterDislike(videoId, sendResponse, deadline, playlist, queueIndex), 100);
        }
      } catch (e) { sendResponse({ok: false, error: String(e)}); }
    });
  };

  // Start the requested queue on browse pages, or resume the player on watch pages. A global
  // ytmusic-play-button-renderer lookup can select an unrelated song card in a shelf.
  const pagePlayButton = () => document.querySelector(
    "ytmusic-detail-header-renderer ytmusic-play-button-renderer, " +
    "ytmusic-responsive-header-renderer ytmusic-play-button-renderer, " +
    "ytmusic-immersive-header-renderer ytmusic-play-button-renderer"
  );
  const clickPlaybackStart = () => {
    const v = nativeVideo();
    if (v && !v.paused) return; // a pending play() must never be toggled back to paused
    clickPlayPause();
  };
  const playbackStarted = () => {
    const v = nativeVideo();
    return !!(v && !v.paused && !v.ended && v.readyState >= 2);
  };
  const playbackDelay = () => new Promise(resolve => setTimeout(resolve, 250));
  let pagePlaybackStart = null;
  const ensurePlaying = async (target = {}) => {
    const serial = playbackCommandSerial;
    const current = () => !receiver.stopped && serial === playbackCommandSerial;
    const identity = () => {
      const state = lastMainAt !== null && Date.now() - lastMainAt < 5000 ? lastMain : domNowPlaying();
      return {videoId: state?.videoId || '', playlist: state?.playlist || ''};
    };
    const page = new URL(location.href);
    const browse = page.pathname.startsWith("/browse/") || page.pathname === "/playlist";
    let pageStart = null;
    const matches = () => {
      const state = identity();
      const playlist = value => (value || '').replace(/^RDAMPL/, '');
    // A token-preserving redirect may replace the requested video. Require
      // its actual URL and player to agree before starting that output, so an
      // old player still visible during loading cannot be resumed instead.
      const redirected = target.playbackId && target.playbackId === playbackId &&
        page.searchParams.get('tcPlayback') === playbackId &&
        !!state.videoId && page.searchParams.get('v') === state.videoId;
      if ((target.videoId && state.videoId !== target.videoId && !redirected) ||
          (target.playlist && playlist(state.playlist) !== playlist(target.playlist))) return false;
      // A browse URL has no song/queue identity until its header starts playback.
      // The previous player can remain audible while the album is loading.
      return !pageStart || !!target.playlist || !!(state.videoId &&
        (state.videoId !== pageStart.previous.videoId || state.playlist !== pageStart.previous.playlist));
    };
    const result = playing => ({playing, ...identity(), ...(playbackId ? {playbackId} : {})});
    if (!current() || (target.playbackId && target.playbackId !== playbackId)) return result(false);
    if (browse && !target.videoId) {
      // Starting a browse page must precede the player-identity check: the new
      // album cannot be the player's queue until its own Play button is clicked.
      // Wait for that header instead of falling back to the previous player's button.
      if (target.playlist && !playlistMatches(target.playlist)) return result(false);
      if (target.url && !target.playlist && new URL(target.url).pathname !== page.pathname) return result(false);
      const main = pagePlayButton();
      if (!main) return result(false);
      const button = main.querySelector("button") || main;
      if (button.disabled || button.getAttribute("aria-disabled") === "true") return result(false);
      const key = target.url || page.href;
      if (!pagePlaybackStart || pagePlaybackStart.key !== key) {
        pagePlaybackStart = {key, previous: identity()};
        button.click();
        await playbackDelay();
      }
      pageStart = pagePlaybackStart;
    }
    // A watch navigation can leave the preceding player alive while its new
    // queue loads. Do not resume or confirm that preceding song.
    if (!current() || !matches()) return result(false);
    const v = nativeVideo();
    const position = v?.currentTime || 0;
    const progressed = () => nativeVideo() === v && matches() &&
      playbackStarted() && v.currentTime > position + .05;
    if (v && v.paused) {
      try {
        // Do not await play(): it can remain pending indefinitely while media is loading.
        const pending = v.play();
        if (pending) pending.catch(() => {});
      } catch (e) {}
    }
    await playbackDelay();
    if (!current()) return result(false);
    if (progressed()) return result(true);
    if (!browse || pageStart) clickPlaybackStart();
    await playbackDelay();
    return result(current() && progressed());
  };

  const captureStatus = np => {
    if (!np) return null;
    const bar = np.playerBar || {}, binding = bar.binding || {};
    // Health probes already request a fresh, correlated MAIN snapshot. Report structure and
    // agreement only: no song credits, account IDs, URLs, or Polymer values leave this probe.
    return {
      hasVideo: !!np.videoId, accountKnown: np.brandKnown === true,
      metadataVerified: np.metadataVerified === true, paused: !!np.paused, muted: !!np.muted,
      barHasVideo: !!bar.videoId, barMatchesVideo: !!np.videoId && bar.videoId === np.videoId,
      ratingMatchesVideo: !!np.videoId && bar.ratingVideoId === np.videoId,
      barHasTitle: !!bar.title, barHasArtist: !!bar.artist,
      barTitleMatches: !!bar.title && bar.title === np.title,
      barArtistMatches: !!bar.artist && bar.artist === np.artist,
      barCandidates: Array.isArray(binding.barIds) ? binding.barIds.length : 0,
      ratingCandidates: Array.isArray(binding.targetIds) ? binding.targetIds.length : 0,
      sources: Array.isArray(binding.sources) ? binding.sources.slice(0, 6)
        .filter(source => source && typeof source === "object").map(source => ({
        source: String(source.source || "").slice(0, 32), present: !!source.present,
        keys: Array.isArray(source.keys) ? source.keys.slice(0, 8).map(key => String(key).slice(0, 32)) : [],
        targetKeys: Array.isArray(source.targetKeys)
          ? source.targetKeys.slice(0, 8).map(key => String(key).slice(0, 32)) : [],
      })) : [],
    };
  };
  const sensorStatus = np => {
    const v = nativeVideo();
    return { ok: true, hasVideo: !!v, paused: !!(v && v.paused), url: location.href,
      receiverRevision: RECEIVER_REVISION, documentToken: receiver.documentToken, mainRevision,
      mainVersion: mainFrameAt === null ? null : SENSOR_VERSION,
      mainAgeMs: mainFrameAt === null ? null : Math.max(0, Date.now() - mainFrameAt),
      capture: captureStatus(np) };
  };
  const onCommand = (msg, _sender, sendResponse) => {
    if (receiver.stopped) return;
    if (msg.type === "sensor-ping") {
      // Fetch readiness needs only this receiver. Health also asks MAIN to sample immediately,
      // so timer throttling in background tabs does not look like a failed sensor.
      if (!msg.main) { sendResponse(sensorStatus()); return; }
      const id = ++sensorProbeSerial;
      const finish = np => {
        if (!sensorProbes.has(id)) return;
        clearTimeout(timer);
        sensorProbes.delete(id);
        sendResponse(sensorStatus(np));
      };
      const timer = setTimeout(finish, 750);
      sensorProbes.set(id, finish);
      try { window.postMessage({ __tcSensorProbe: { version: SENSOR_VERSION, id } }, targetOrigin); }
      catch (e) { finish(); }
      return true;
    }
    if (msg.type === "cancel-rating") {
      if (msg.ratingId === activeRatingId) ratingCommandSerial += 1;
      return;
    }
    if (msg.type === "rate") {
      activeRatingId = msg.ratingId;
      const command = ++ratingCommandSerial;
      probePlayer(snapshot => {
        const reply = result => sendResponse({...result, diagnostics: {
          receiverRevision: RECEIVER_REVISION,
          mainVersion: mainFrameAt === null ? null : SENSOR_VERSION, mainRevision,
          requested: msg.videoId || "", player: snapshot?.videoId || "",
          control: snapshot?.playerBar?.ratingVideoId || "",
          accountKnown: !!snapshot?.brandKnown,
          accountMatches: !!snapshot?.brandKnown && snapshot.brandId === msg.brandId,
          binding: snapshot?.playerBar?.binding || null,
        }});
        try {
          if (receiver.stopped || command !== ratingCommandSerial) {
            reply({ok: false, error: "Native rating superseded"});
            return;
          }
          if (msg.expiresAt !== undefined && (!Number.isFinite(msg.expiresAt) || Date.now() >= msg.expiresAt)) {
            reply({ok: false, error: "Native rating deadline expired"});
            return;
          }
          if (msg.brandId !== undefined && (!snapshot?.brandKnown || snapshot.brandId !== msg.brandId)) {
            reply({ok: false, retryable: !snapshot?.brandKnown,
              error: "Player account is unavailable or different"});
            return;
          }
          const result = clickRate(msg.action, msg.videoId, snapshot, msg.likeStatus);
          if (!result.ok) { reply(result); return; }
          const sameOccurrence = (msg.playlist === undefined || snapshot?.playlist === msg.playlist) &&
            (msg.queueIndex === undefined || snapshot?.queueItem?.index === msg.queueIndex);
          if (!msg.skip || msg.likeStatus !== "DISLIKE" || !sameOccurrence) {
            if (msg.likeStatus) confirmRating(msg.videoId, msg.likeStatus, reply);
            else reply(result);
            return;
          }
          // Let the native rating settle before skipping; it can advance playback itself.
          skipAfterDislike(msg.videoId, reply, Date.now() + 2000, msg.playlist, msg.queueIndex);
        }
        catch (e) { reply({ok: false, error: String(e)}); }
      });
      return true;
    }
    if (msg.type === "next") {
      // One retained worker intent may arrive again after a lost reply or worker
      // suspension. Keep its execution in this document, beside the native click,
      // so an uncertain response can never turn one request into two advances.
      const command = retainedCommand('nextIntent', msg, sendResponse);
      if (!command) return true;
      const {finish} = command;
      probePlayer(snapshot => {
        try {
          if (!snapshot?.videoId || msg.brandId !== undefined && !snapshot.brandKnown) {
            command.retry();
            finish({ok: false});
            return;
          }
          if (msg.brandId !== undefined && (!snapshot?.brandKnown || snapshot.brandId !== msg.brandId)) {
            finish({ok: false, stale: true, error: "Player account is unavailable or different"});
            return;
          }
          if ((msg.playlist !== undefined && snapshot?.playlist !== msg.playlist) ||
              (msg.queueIndex !== undefined && snapshot?.queueItem?.index !== msg.queueIndex)) {
            finish({ok: false, stale: true});
            return;
          }
          const result = clickNext(msg.videoId, snapshot, msg.ratingAdvance === true);
          if (result.ok) confirmNext(msg.videoId, outcome => finish({...outcome, attempted: true}),
            Date.now() + 2500, snapshot);
          else {
            // A missing button is safe to retry. A different song is a stale
            // occurrence and must not become a command for that new song.
            if (snapshot?.videoId === msg.videoId) command.retry();
            finish({...result, stale: !!snapshot?.videoId && snapshot.videoId !== msg.videoId});
          }
        }
        catch (e) { finish({ok: false, attempted: true, error: String(e)}); }
      });
      return true;
    }
    if (msg.type === "player-control") {
      if (msg.confirm) {
        if (msg.action === 'seek') {
          // Absolute seeking is also one operation: replaying it after a lost
          // reply would repeatedly rewind an otherwise progressing song.
          const command = retainedCommand('seekIntent', msg, sendResponse);
          if (!command) return true;
          controlPlayback(msg).then(result => {
            if (!result.attempted && !result.stale) command.retry();
            command.finish(result);
          }, () => command.finish({ok: false, attempted: true}));
          return true;
        }
        controlPlayback(msg).then(sendResponse, error => sendResponse({ok: false, error: String(error)}));
        return true;
      }
      playbackCommandSerial += 1;
      const control = snapshot => {
        const video = nativeVideo();
        if (!video || (msg.resumeOnly && (!msg.videoId || snapshot?.videoId !== msg.videoId))) return;
        if ((msg.action === "play" && !video.paused) || (msg.action === "pause" && video.paused)) return;
        clickPlayPause();
      };
      if (msg.resumeOnly) probePlayer(control);
      else control(null);
      return;
    }
    if (msg.type === "ensure-playing") {
      ensurePlaying(msg).then(sendResponse, () => sendResponse({ playing: false }));
      return true; // keep the response channel open until playback has been checked
    }
    if (msg.type === 'pause-for-tv') {
      playbackCommandSerial += 1;
      let attempts = 0;
      const confirm = () => {
        if (receiver.stopped) { sendResponse({ok: false}); return; }
        const video = nativeVideo();
        if (!video || video.paused) { sendResponse({ok: true, paused: true}); return; }
        if (++attempts >= 30) { sendResponse({ok: false, paused: false}); return; }
        setTimeout(confirm, 50);
      };
      try {
        const video = nativeVideo();
        if (video && !video.paused) clickPlayPause();
        confirm();
      } catch (error) { sendResponse({ok: false, error: String(error)}); }
      return true;
    }
    if (msg.type === "pause") {
      playbackCommandSerial += 1;
      // Pause only a playing tab, so this never resumes an already-paused player.
      try {
        const v = nativeVideo();
        if (v && !v.paused) clickPlayPause();
      } catch (e) {}
      return;
    }
    if (msg.type === "resync-now") {
      // Reconnect needs a fresh player identity and verification result. The DOM can restore
      // presence while MAIN answers, but cannot turn stale bar bindings into a persisted play.
      lastNowPlaying = "";
      const np = domNowPlaying();
      if (np) report(np);
      try { window.postMessage({ __tcSensorProbe: { version: SENSOR_VERSION,
        id: ++sensorProbeSerial } }, targetOrigin); } catch (e) {}
      return;
    }
    if (msg.type === "refresh-view") {
      // Coalesce edits to this playlist until a reload can reconcile the view/queue without
      // interrupting music. The periodic sensor retries the original request after playback stops.
      if (!playlistMatches(msg.playlist)) return;
      pendingPlaylistRefresh = msg.playlist;
      reconcilePlaylistRefresh();
      return;
    }
    if (msg.type !== "fetch") return;
    (async () => {
      if (!isAllowed(msg.url)) {
        sendResponse({ status: 0, body: JSON.stringify({ error: "blocked by allowlist" }) });
        return;
      }
      try {
        const resp = await fetch(msg.url, {
          method: msg.method,
          ...(Number.isInteger(msg.timeoutMs) && msg.timeoutMs > 0
            ? {signal: AbortSignal.timeout(Math.min(msg.timeoutMs, 30000))} : {}),
          credentials: "include",
          headers: {
            "Content-Type": "application/json",
            Authorization: msg.auth,
            "X-Origin": "https://music.youtube.com",
            "X-Goog-AuthUser": "0",
          },
          body: msg.method === "POST" ? JSON.stringify(msg.body || {}) : undefined,
        });
        const retry = resp.headers?.get("Retry-After");
        const headers = typeof retry === "string" && retry.length <= 256 && !/[\r\n]/.test(retry)
          ? {"retry-after": retry} : {};
        sendResponse({ status: resp.status, body: await resp.text(), headers,
          timeZone: Intl.DateTimeFormat().resolvedOptions().timeZone });
      } catch (e) {
        sendResponse({ status: 0, body: JSON.stringify({ error: String(e) }) });
      }
    })();
    return true; // async sendResponse
  };
  chrome.runtime.onMessage.addListener(onCommand);
  cleanups.push(() => chrome.runtime.onMessage.removeListener(onCommand));

  // Now-playing: the isolated world cannot read the page's MediaSession, so the primary source is a
  // MAIN-world companion (nowplaying_main.js) that reads it and postMessages track changes here. We
  // also poll the player-bar DOM as a fallback. Either source feeds report(); dedup keeps it quiet.
  let lastNowPlaying = previous?.lastNowPlaying || "";
  let lastNowPlayingPlaylist = previous?.lastNowPlayingPlaylist || "";
  let lastNowPlayingAlbum = previous?.lastNowPlayingAlbum || "";
  let endedPlayback = null;
  let replayAwaitingOutput = null;
  let lastAccount = null; // null means unknown; an empty brandId means the verified main account.
  const report = (np) => {
    if (!np || !np.title) return;
    const vid = np.videoId || "";
    const lst = np.playlist || "";
    if (endedPlayback && vid && vid !== endedPlayback.videoId && np.videoVerified && !np.paused)
      endedPlayback = null;
    if (replayAwaitingOutput) {
      if (vid !== replayAwaitingOutput.videoId || lst !== replayAwaitingOutput.playlist ||
          (np.brandId || "") !== replayAwaitingOutput.brandId) {
        replayAwaitingOutput = null;
      } else if (!np.paused && !np.muted && np.outputReady === true) {
        lastNowPlaying = "";
        receiver.lastNowPlaying = "";
        replayAwaitingOutput = null;
      }
    }
    const replayPending = replayAwaitingOutput !== null;
    const position = Number.isFinite(np.position) && np.position >= 0 ? np.position : null;
    const duration = Number.isFinite(np.duration) && np.duration > 0 ? np.duration : null;
    if (np.videoVerified && resumeAttempt && vid !== resumeAttempt.before.videoId) resumeAttempt = null;
    const resumeUnverified = unverifiedResume(vid);
    // MAIN captures these fields together with the bar's identity. DOM fallback must prove its
    // identity too; a bar still showing the preceding song cannot rate the new playing video.
    const bar = np.playerBar || domNowPlaying();
    const matches = !!vid && bar && bar.videoId === vid;
    const ratingMatches = !!vid && bar && (bar.ratingVideoId ?? bar.videoId) === vid;
    const likeStatus = ratingMatches ? bar.likeStatus || "" : "";
    const albumBrowseId = matches ? bar.albumBrowseId || "" : "";
    // The MediaSession and DOM can format the same title/artist differently. Use the video id
    // when available so switching sources does not re-report a play. Account/rating changes still do.
    // A known native video may already be recordable without trusted credits. Retry
    // when those credits arrive as well, so a previously unknown video can be learned.
    const key = JSON.stringify([np.brandId, vid || [np.title, np.artist], likeStatus,
      np.metadataVerified === true]);
    // Only the player can verify which queue owns the same video after a new launch.
    const changedQueue = np.videoVerified === true && (lst
      ? lst !== lastNowPlayingPlaylist : albumBrowseId && albumBrowseId !== lastNowPlayingAlbum);
    // The backend ages this card out when the YTM tab disappears. Keep its presence fresh when
    // paused or unchanged, without recording another play. Chrome can throttle both sensors in a
    // background tab, causing them to take turns reporting the same paused track.
    if (np.paused || !vid || !np.brandKnown ||
        (np.metadataVerified !== true && np.videoVerified !== true) || np.bindingConflict ||
        resumeUnverified || replayPending || (key === lastNowPlaying && !changedQueue)) {
      // Carry the current snapshot as well as presence. Chrome can suspend/throttle this page while
      // audio devices change; if that gap exceeds the backend's stale-card timeout, a presence-only
      // heartbeat cannot rebuild Now Playing and the UI stays blank until the next track. This frame
      // is still a heartbeat (never a persisted play), but is now self-healing.
      try { chrome.runtime.sendMessage({
        type: "now-heartbeat", title: np.title, artist: np.artist, thumbnail: np.thumbnail, playbackId,
        metadataVerified: np.metadataVerified === true,
        videoVerified: np.videoVerified === true,
        outputReady: np.outputReady === true, ended: np.ended === true, playbackFailure: np.playbackFailure,
        likeStatus, videoId: vid, playlist: lst, queueItem: np.queueItem, albumBrowseId, position, duration, paused: !!np.paused,
        durationVideoId: np.durationVideoId,
        muted: !!np.muted, bindingConflict: !!np.bindingConflict, resumeUnverified,
        brandKnown: !!np.brandKnown, brandId: np.brandId || "",
      }); } catch (e) {}
      return;
    }
    lastNowPlayingAlbum = albumBrowseId || (key === lastNowPlaying ? lastNowPlayingAlbum : "");
    receiver.lastNowPlayingAlbum = lastNowPlayingAlbum;
    lastNowPlaying = key;
    receiver.lastNowPlaying = key;
    lastNowPlayingPlaylist = lst;
    receiver.lastNowPlayingPlaylist = lst;
    chrome.runtime.sendMessage({
      type: "play", title: np.title, artist: np.artist, thumbnail: np.thumbnail, playbackId,
      metadataVerified: np.metadataVerified === true,
      videoVerified: np.videoVerified === true,
      outputReady: np.outputReady === true, ended: np.ended === true, playbackFailure: np.playbackFailure,
      likeStatus, videoId: vid, playlist: lst, queueItem: np.queueItem, albumBrowseId, position, duration,
      durationVideoId: np.durationVideoId, bindingConflict: !!np.bindingConflict,
      listeningId: np.listeningId,
      brandId: np.brandId || "", brandKnown: true,
      paused: !!np.paused, muted: !!np.muted, timeZone: Intl.DateTimeFormat().resolvedOptions().timeZone,
    });
  };
  let lastMainAt = null;
  let lastMain = null;
  let lastPlayer = null;   // #91 latest playback point, for the pagehide goodbye
  const onMainMessage = (ev) => {
    if (receiver.stopped) return;
    if (ev.source !== window || ev.origin !== targetOrigin || !ev.data) return;
    // Store updates can leave a legacy MAIN-world interval in the page. Its URL-derived identity
    // must not compete with the new player-derived sensor injected without interrupting music.
    if ((ev.data.__tcPlayer || ev.data.__tcNow) && ev.data.__tcSensorVersion !== SENSOR_VERSION) return;
    if (ev.data.__tcPlayer) {
      const p = ev.data.__tcPlayer;
      if (p.kind === "playback_ended") {
        if (p.videoId && !unverifiedResume(p.videoId)) {
          try {
            chrome.runtime.sendMessage({
              type: "playback_ended",
              videoId: p.videoId,
              playlist: p.playlist || "",
              playbackId,
              brandId: p.brandId || "",
              brandKnown: p.brandKnown === true,
              outputEnded: p.outputEnded === true,
              queueItem: p.queueItem ?? null,
            }).catch(() => {});
          } catch {}
        }
        return;
      }
      if (p.kind === "ended" && p.outputEnded === true && !unverifiedResume(p.videoId)) {
        if (p.brandKnown && p.videoId) endedPlayback = {
          videoId: p.videoId, playlist: p.playlist, brandId: p.brandId || ""
        };
        try {
          chrome.runtime.sendMessage({type: "pevent", kind: "mixed-ended", videoId: p.videoId, playbackId}).catch(() => {});
        } catch {}
      }
      lastAccount = p.brandKnown ? { brandId: p.brandId || "" } : null;
      if (!p.brandKnown) return; // Unknown account must not become main-account playback history.
      if (p.kind === "native-playing") {
        if (endedPlayback && p.videoId === endedPlayback.videoId &&
            p.playlist === endedPlayback.playlist && (p.brandId || "") === endedPlayback.brandId &&
            ["media-event", "media-sample"].includes(p.playingSource)) {
          replayAwaitingOutput = endedPlayback;
        }
        endedPlayback = null;
      }
      if (p.kind !== "native-playing") {
        lastPlayer = { videoId: p.videoId, playlist: p.playlist, position: p.position,
          duration: p.duration, brandId: p.brandId };
      }
      if (unverifiedResume(p.videoId) && (p.kind === "tick" || p.kind === "ended" || p.kind === "track_exit" ||
          p.kind === "native-playing" || p.kind === "listening" ||
          p.kind === "state" && p.state === "playing")) return;
      try { chrome.runtime.sendMessage({...p, type: "pevent", playbackId}); } catch (e) {}
      return;
    }
    if (ev.data.__tcCuration) {
      // Legacy/unknown observers cannot prove which account made the action.
      if (ev.data.__tcCuration.brandKnown !== true) return;
      try { chrome.runtime.sendMessage(Object.assign({ type: "pevent" }, ev.data.__tcCuration)); } catch (e) {}
      return;
    }
    if (!ev.data.__tcNow) return;
    mainFrameAt = Date.now(); // Incomplete snapshots still prove that MAIN is alive.
    mainRevision = ev.data.__tcSensorRevision ?? null;
    if (!Number.isSafeInteger(mainRevision) || mainRevision < MIN_SENSOR_REVISION) return;
    const finishProbe = sensorProbes.get(ev.data.__tcSensorProbeId);
    const np = ev.data.__tcNow;
    lastAccount = np.brandKnown ? { brandId: np.brandId || "" } : null;
    if (np.videoId && np.title) {
      lastMainAt = Date.now();
      lastMain = np;
      report(np);
    } else {
      // A live but incomplete MAIN sensor must not starve a usable player-bar fallback.
      lastMainAt = null;
      const fallback = domNowPlaying();
      if (fallback && np.playerBar) fallback.playerBar = np.playerBar;
      report(fallback);
    }
    if (finishProbe) finishProbe(np);
  };
  window.addEventListener("message", onMainMessage);
  cleanups.push(() => window.removeEventListener("message", onMainMessage));
  const onPageHide = () => {
    playbackCommandSerial += 1;
    stopPlaybackMeter?.();
    // Report the departing document with the last track's playback details.
    try {
      if (lastPlayer) {
        const player = unverifiedResume(lastPlayer.videoId) ? {brandId: lastPlayer.brandId} : lastPlayer;
        chrome.runtime.sendMessage({...player, type: "pevent", kind: "bye", playbackId});
      }
    } catch (e) {}
  };
  window.addEventListener("pagehide", onPageHide);
  cleanups.push(() => window.removeEventListener("pagehide", onPageHide));
  const domNowPlaying = () => {
    const t = document.querySelector(".title.ytmusic-player-bar") ||
              document.querySelector("ytmusic-player-bar .title");
    const b = document.querySelector(".byline.ytmusic-player-bar") ||
              document.querySelector("ytmusic-player-bar .byline");
    const img = document.querySelector("img.image.ytmusic-player-bar") ||
                document.querySelector("ytmusic-player-bar img");
    if (t && t.textContent.trim()) {
      const v = nativeVideo();
      let videoId = "", playlist = "";
      // Only the player bar describes playback. A browsed watch/playlist URL is unrelated.
      const link = document.querySelector('ytmusic-player-bar a[href*="watch?"]');
      try {
        if (link) {
          const u = new URL(link.href, location.href);
          videoId = u.searchParams.get("v") || "";
          if (videoId) playlist = u.searchParams.get("list") || "";
        }
        if (img) {
          const u = new URL(img.src);
          const match = /\/vi(?:_webp)?\/([^/]+)/.exec(u.pathname);
          if (u.hostname.endsWith(".ytimg.com") && match) {
            if (videoId && videoId !== match[1]) { videoId = ""; playlist = ""; }
            else videoId = match[1];
          }
        }
      } catch (e) {}
      let albumBrowseId = "";
      const albumLink = document.querySelector(
        'ytmusic-player-bar a[href*="/browse/MPRE"], ' +
        'ytmusic-player-bar a[href*="/browse/FEmusic_library_privately_owned_release_detail"]');
      if (videoId && albumLink) {
        try { albumBrowseId = decodeURIComponent(new URL(albumLink.href, location.href).pathname.split("/browse/")[1] || ""); } catch (e) {}
      }
      // Keep the actual queue through MAIN-world throttling only when the DOM confirms its song.
      let queueItem;
      if (videoId && lastMain && lastMain.videoId === videoId && lastAccount &&
          lastMain.brandKnown && lastMain.brandId === lastAccount.brandId) {
        playlist = lastMain.playlist || "";
        if (lastMainAt !== null && Date.now() - lastMainAt <= 10000) queueItem = lastMain.queueItem;
      }
      return {
        title: t.textContent.trim(),
        // Matching DOM fields describe the bar, not proof that its bindings describe the player.
        // Only a fresh MAIN sample can verify metadata for a persisted play.
        metadataVerified: false,
        artist: b ? b.textContent.trim().split("•")[0].trim() : "",
        thumbnail: img ? img.src : "",
        videoId, playlist, queueItem, likeStatus: videoId ? readLikeStatus() : "", albumBrowseId,
        // Only MAIN can read the per-song player clock. A media stream may span songs.
        position: null,
        duration: null,
        brandKnown: lastAccount !== null,
        brandId: lastAccount ? lastAccount.brandId : "",
        paused: !v || v.paused,
        muted: !!v && (v.muted || v.volume === 0),
      };
    }
    return null;
  };
  const fallbackTimer = setInterval(() => {
    // Deferred playlist edits must progress even while the primary now-playing sensor is healthy.
    reconcilePlaylistRefresh();
    // A complete MAIN snapshot is primary. Fall back when it is unavailable, incomplete, or stale.
    if (lastMainAt !== null && Date.now() - lastMainAt < 5000) return;
    if (typeof document !== "undefined" && document.hidden && lastMain && lastMain.paused) return;
    const np = domNowPlaying();
    if (np) report(np);
  }, 2000);
  cleanups.push(() => clearInterval(fallbackTimer));
})();
