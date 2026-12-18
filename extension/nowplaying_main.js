// Runs in the PAGE's main world (declared with "world": "MAIN"), so it can read YouTube Music's
// real navigator.mediaSession and <video> element, which the isolated content script cannot see.
// Posts the current track (__tcNow) plus raw player events (__tcPlayer, #91) to the
// isolated content script via window.postMessage. Dumb sensor: no judgments here, the server
// classifies skips/completions/sessions from the raw stream.
(function () {
  var SENSOR_VERSION = 4;
  var SENSOR_REVISION = 35; // Implementation changes can replace a compatible, healthy sensor.
  var targetOrigin = typeof location !== "undefined" && location.origin ? location.origin : "https://music.youtube.com";
  var previous = window.__tcNowPoller;
  if (previous && previous.version === SENSOR_VERSION && Number.isSafeInteger(previous.revision) &&
      previous.revision >= SENSOR_REVISION && !previous.stopped &&
      previous.lastSampleAt != null && Date.now() - previous.lastSampleAt < 10000) return;
  if (previous && previous.stop) previous.stop();

  var TICK_MS = 30000;   // position heartbeat while playing (crash insurance)
  var last = { videoId: "", playlist: "", position: 0, duration: 0, furthestPosition: null };
  var lastEndedKey = "";
  var lastTickAt = 0;
  var bindings = [];
  var boundVideo = null;
  var startedTrack = null;
  // Keep the counter when updating the sensor in a still-playing document.
  var listening = previous && previous.listening || {};

  function measureListening(v, info, finish) {
    var identity = account();
    var key = identity.brandKnown && info.videoId ? identity.brandId + ':' + info.videoId : '';
    var clock = typeof performance !== 'undefined' ? performance.now() : Date.now();
    if (!key) { listening.active = false; return; }
    if (listening.key !== key || listening.finished && v && !v.paused && !v.ended && !info.ended) {
      listening.key = key;
      listening.id = typeof crypto !== 'undefined' && crypto.randomUUID ? crypto.randomUUID() :
        Date.now() + '-' + Math.random().toString(36).slice(2);
      listening.seconds = 0;
      listening.active = false;
      listening.finished = false;
      listening.sentId = null;
      listening.sentSeconds = null;
    }
    // Count advancing audio, bounded by elapsed real time, never a seek jump or
    // the song's length. Media events close intervals at pause/mute/buffer/seek.
    if (v && listening.active && listening.video === v && !v.seeking &&
        !info.bindingConflict && !adPlaying()) {
      var progress = (v.currentTime - listening.position) / listening.rate;
      var elapsed = (clock - listening.clock) / 1000;
      if (progress > 0 && elapsed > 0) listening.seconds += Math.min(progress, elapsed);
    }
    listening.clock = clock;
    listening.video = v;
    listening.position = v ? v.currentTime : 0;
    listening.rate = v && v.playbackRate > 0 ? v.playbackRate : 1;
    listening.active = !!(v && !v.paused && !v.ended && !info.ended && !v.seeking &&
      !v.muted && v.volume !== 0 && v.readyState >= 3 && !info.bindingConflict && !adPlaying());
    if (finish) { listening.finished = true; listening.active = false; }
  }

  function reportListening() {
    if (!listening.id) return;
    if (!listening.active && listening.sentId === listening.id &&
        !(listening.seconds > (listening.sentSeconds || 0))) return;
    if (listening.seconds > 0 || listening.active) {
      post('listening', { listeningId: listening.id, audibleSeconds: listening.seconds });
      listening.sentId = listening.id;
      listening.sentSeconds = listening.seconds;
    }
  }

  function adPlaying() {
    return !!document.querySelector("#movie_player.ad-showing, #movie_player.ad-interrupting");
  }

  function nativeVideo() {
    return document.querySelector("#movie_player video") ||
      document.querySelector("ytmusic-player video") || document.querySelector("video");
  }

  function playerInfo() {
    // The URL describes the page being browsed, which can differ from the playing song/queue.
    // Read both identifiers from the same player instead; unknown context stays empty.
    var info = { videoId: "", playlist: "", title: "", artist: "", thumbnail: "",
                 position: null };
    try {
      var host = document.querySelector("ytmusic-player");
      var player = document.querySelector("#movie_player");
      if (!player || typeof player.getVideoData !== "function") player = host && host.playerApi;
      var data = player && player.getVideoData && player.getVideoData();
      if (data) {
        info.videoId = data.video_id || "";
        info.title = data.title || "";
        info.artist = data.author || "";
      }
      if (info.videoId && player.getPlaylistId) info.playlist = player.getPlaylistId() || "";
      try {
        // Music's media timeline can span songs. Its player reports completion
        // of the song even when the underlying element only becomes paused.
        var state = player && player.getPlayerState && player.getPlayerState();
        var stateVideo = player && player.getVideoData && player.getVideoData();
        info.ended = state === 0 && !!info.videoId && stateVideo?.video_id === info.videoId;
      } catch (e) {}
      // Music's getDuration() grows with buffering, and the raw media timeline can span
      // songs. Read elapsed time from the player and full length only from song metadata.
      try {
        var position = player && player.getCurrentTime && player.getCurrentTime();
        if (info.videoId && Number.isFinite(position) && position >= 0) {
          // A getter can expose a changing player. Do not attach a clock to another song.
          var after = player.getVideoData();
          if (after && after.video_id === info.videoId) {
            info.position = position;
          }
        }
      } catch (e) {}
      // Album-art URLs often have no video ID. The player response supplies that identity
      // separately, so it can cover a stale/missing bar without trusting stale MediaSession art.
      if (info.videoId && typeof player.getPlayerResponse === "function") {
        var response = player.getPlayerResponse();
        var details = response && response.videoDetails;
        if (details?.videoId && details.videoId !== info.videoId) info.bindingConflict = true;
        if (details && details.videoId === info.videoId) {
          if (['UNPLAYABLE', 'ERROR'].includes(response.playabilityStatus?.status))
            info.playbackFailure = 'youtube_unplayable';
          var length = details.lengthSeconds;
          var duration = typeof length === "number" ? length :
            (typeof length === "string" && /^\d+(?:\.\d+)?$/.test(length) ? Number(length) : NaN);
          var current = player.getVideoData();
          if (current && current.video_id === info.videoId &&
              Number.isFinite(duration) && duration > 0 && duration <= 86400) {
            info.duration = duration;
            info.durationVideoId = details.videoId;
          }
        }
        var thumbs = details && details.thumbnail && details.thumbnail.thumbnails;
        if (details && details.videoId === info.videoId && Array.isArray(thumbs)) {
          for (var i = thumbs.length - 1; i >= 0; i--) {
            if (thumbs[i] && typeof thumbs[i].url === "string" && thumbs[i].url) {
              info.thumbnail = thumbs[i].url;
              break;
            }
          }
        }
      }
    } catch (e) {}
    // Native queue wrappers retain the planned video while their counterpart
    // plays. Correlate the selected item with this exact player, never the page
    // URL or a guessed title, and keep playlist positions from its endpoint.
    try {
      var normalizePlaylist = function (value) {
        return typeof value === "string" ? value.replace(/^RDAMPL/, "").replace(/^VL/, "") : "";
      };
      var queueHost = document.querySelector('ytmusic-player-queue');
      var queue = queueHost && (queueHost.queue || queueHost.polymerController?.queue);
      var state = queue?.store?.store?.getState?.()?.queue;
      var index = state?.selectedItemIndex;
      var entry = Number.isSafeInteger(index) && index >= 0 ? state?.items?.[index] : null;
      var wrapper = entry?.playlistPanelVideoWrapperRenderer;
      var primary = entry?.playlistPanelVideoRenderer || wrapper?.primaryRenderer?.playlistPanelVideoRenderer;
      var counterparts = Array.isArray(wrapper?.counterpart) ? wrapper.counterpart : [];
      var renderers = [];
      if (primary) renderers.push(primary);
      for (var j = 0; j < counterparts.length; j++) {
        var counterpartRenderer = counterparts[j]?.counterpartRenderer?.playlistPanelVideoRenderer;
        if (counterpartRenderer) renderers.push(counterpartRenderer);
      }
      var videoIds = [];
      for (var j = 0; j < renderers.length && videoIds.length < 8; j++) {
        var cid = renderers[j]?.videoId;
        if (typeof cid === "string" && cid && cid.length <= 128 && videoIds.indexOf(cid) === -1) {
          videoIds.push(cid);
        }
      }
      var correlated = !!info.videoId && videoIds.indexOf(info.videoId) !== -1;
      var playingList = normalizePlaylist(info.playlist);
      var primaryEndpoint = primary?.navigationEndpoint?.watchEndpoint;
      var primaryList = normalizePlaylist(primaryEndpoint?.playlistId);
      var endpoint = null;
      if (playingList && (!primaryList || primaryList === playingList)) {
        for (var j = 0; j < renderers.length; j++) {
          var watch = renderers[j]?.navigationEndpoint?.watchEndpoint;
          if (normalizePlaylist(watch?.playlistId) === playingList) {
            endpoint = watch;
            break;
          }
        }
      }
      var current = player && player.getVideoData && player.getVideoData();
      // Queue selection can lag behind the actual player after Next. It may
      // identify an occurrence only when correlated; it cannot veto audio whose
      // identity comes from the player and its matching response.
      if (info.videoId && playingList && correlated && endpoint &&
          current?.video_id === info.videoId && normalizePlaylist(player.getPlaylistId()) === playingList) {
        info.queueItem = {videoId: primary?.videoId || videoIds[0], playlist: info.playlist};
        if (videoIds.length > 1) info.queueItem.videoIds = videoIds;
        if (Number.isSafeInteger(endpoint.index) && endpoint.index >= 0) info.queueItem.index = endpoint.index;
      }
    } catch (e) {}
    return info;
  }
  function account() {
    try {
      var cfg = window.ytcfg;
      if (cfg && cfg.get) {
        var delegated = cfg.get("DELEGATED_SESSION_ID");
        // An absent config is not proof of the main account. A populated signed-in config with
        // no delegated session is; an explicit delegated session also identifies the account.
        if ((typeof delegated === "string" && delegated) || cfg.get("LOGGED_IN") === true) {
          return { brandKnown: true, brandId: delegated || "" };
        }
      }
    } catch (e) {}
    return { brandKnown: false, brandId: "" };
  }
  function playerBarInfo(includeBinding, info, preferButtons) {
    var bar = { videoId: "", ratingVideoId: "", title: "", artist: "", thumbnail: "", likeStatus: "", albumBrowseId: "" };
    // Only correlated probes include diagnostics. Keep field names and candidate IDs bounded;
    // never copy Polymer objects, account config, or arbitrary page data into bridge logs.
    if (includeBinding) bar.binding = {sources: [], barIds: [], targetIds: []};
    try {
      var host = document.querySelector("ytmusic-player-bar");
      var title = document.querySelector(".title.ytmusic-player-bar") || document.querySelector("ytmusic-player-bar .title");
      var byline = document.querySelector(".byline.ytmusic-player-bar") || document.querySelector("ytmusic-player-bar .byline");
      var img = document.querySelector("img.image.ytmusic-player-bar") || document.querySelector("ytmusic-player-bar img");
      var link = document.querySelector('ytmusic-player-bar a[href*="watch?"]');
      var rating = document.querySelector("ytmusic-player-bar ytmusic-like-button-renderer");
      if (bar.binding) {
        bar.binding.host = !!host;
        bar.binding.renderer = !!rating;
        bar.binding.likeButton = !!(rating && rating.querySelector("#button-shape-like button"));
        bar.binding.dislikeButton = !!(rating && rating.querySelector("#button-shape-dislike button"));
      }
      // Music can move Polymer data onto its controller, and album artwork need not contain
      // a video ID. The rating renderer's own target also identifies the bound song.
      function keys(value) {
        return value && typeof value === "object" ? Object.keys(value).slice(0, 8)
          .map(function (key) { return key.slice(0, 32); }) : [];
      }
      function dataFor(element, source) {
        var values = element ? [element.data, element.polymerController && element.polymerController.data,
                               element.__data && element.__data.data] : [];
        if (bar.binding) values.forEach(function (value, index) {
          bar.binding.sources.push({source: source + [".data", ".polymerController.data", ".__data.data"][index],
            present: !!value, keys: keys(value), targetKeys: keys(value && value.target)});
        });
        return values.filter(Boolean);
      }
      var targets = dataFor(rating, "rating").map(function (data) { return data.target && data.target.videoId; })
        .filter(function (id) { return typeof id === "string" && id; });
      if (bar.binding) bar.binding.targetIds = targets.map(function (id) { return id.slice(0, 64); });
      // MAIN can read Polymer's track data even when album art has no video ID and the bar has
      // no watch link. Reject conflicting identifiers while its bindings catch up to a change.
      var ids = [];
      dataFor(host, "bar").forEach(function (data) {
        if (typeof data.videoId === "string" && data.videoId) ids.push(data.videoId);
      });
      if (link) {
        var id = new URL(link.href, location.href).searchParams.get("v");
        if (id) ids.push(id);
      }
      bar.thumbnail = (img && img.src) || "";
      if (bar.thumbnail) {
        var u = new URL(bar.thumbnail);
        var match = /\/vi(?:_webp)?\/([^/]+)/.exec(u.pathname);
        if (u.hostname.endsWith(".ytimg.com") && match) ids.push(match[1]);
      }
      if (bar.binding) bar.binding.barIds = ids.map(function (id) { return id.slice(0, 64); });
      if (ids.length && ids.every(function (id) { return id === ids[0]; })) bar.videoId = ids[0];
      // Rating identity is independent of recording credits. A missing bar ID need not block
      // a verified rating target, but that target alone cannot certify title/artist for history.
      if (targets.length) {
        if (targets.every(function (id) { return id === targets[0]; }) &&
            (!ids.length || bar.videoId === targets[0])) bar.ratingVideoId = targets[0];
      } else {
        bar.ratingVideoId = bar.videoId;
      }
      bar.title = title ? title.textContent.trim() : "";
      bar.artist = byline ? byline.textContent.trim().split("•")[0].trim() : "";
      // Some Music layouts expose neither bar data nor a video-specific link/image. The native
      // rating target still identifies the player. It can bind these credits only when BOTH
      // exactly agree with that same player's fresh title/author; a target alone is insufficient.
      // Existing conflicting bar IDs must never be bypassed by matching text.
      var infoArtist = (info && info.artist || "").replace(/\s*-\s*Topic$/i, "");
      if (!ids.length && info && info.videoId && bar.ratingVideoId === info.videoId &&
          bar.title && bar.artist && bar.title === info.title &&
          (bar.artist === info.artist || bar.artist === infoArtist)) {
        bar.videoId = info.videoId;
      }
      if (rating && bar.ratingVideoId) {
        var like = rating.querySelector("#button-shape-like button");
        var dislike = rating.querySelector("#button-shape-dislike button");
        var pressed = (like && like.getAttribute("aria-pressed") === "true") ? "LIKE" :
           (dislike && dislike.getAttribute("aria-pressed") === "true") ? "DISLIKE" :
           (like && like.getAttribute("aria-pressed") === "false" &&
            dislike && dislike.getAttribute("aria-pressed") === "false") ? "INDIFFERENT" : "";
        bar.likeStatus = (preferButtons && pressed) || rating.getAttribute("like-status") || pressed;
      }
      if (!bar.videoId) return bar;
      var album = document.querySelector('ytmusic-player-bar a[href*="/browse/MPRE"], ' +
        'ytmusic-player-bar a[href*="/browse/FEmusic_library_privately_owned_release_detail"]');
      if (album) bar.albumBrowseId = decodeURIComponent(new URL(album.href, location.href).pathname.split("/browse/")[1] || "");
    } catch (e) {}
    return bar;
  }

  var thumbObserver, thumbHost, thumbs;
  var thumbSelector = "ytmusic-like-button-renderer";
  function watchThumbs(info, bar, identity) {
    if (typeof MutationObserver === "undefined") return;
    var host = document.querySelector("ytmusic-player-bar");
    if (host !== thumbHost) {
      thumbObserver?.disconnect();
      thumbHost = host;
      if (host) {
        thumbObserver = new MutationObserver(onThumbs);
        thumbObserver.observe(host, {subtree: true, childList: true, attributes: true,
          attributeFilter: ["like-status", "aria-pressed"], attributeOldValue: true});
      }
    }
    var renderer = host?.querySelector(thumbSelector);
    if (!renderer || !identity.brandKnown || !info.videoId || info.bindingConflict ||
        info.videoId !== bar.ratingVideoId || adPlaying()) {
      thumbs = null;
    } else if (thumbs?.renderer !== renderer || thumbs.video !== info.videoId || thumbs.brand !== identity.brandId) {
      // Initial paint and rebinding to a different song are snapshots, never clicks.
      thumbs = {renderer: renderer, video: info.videoId, brand: identity.brandId, status: bar.likeStatus};
    } else {
      bar.likeStatus = thumbs.status;
    }
  }

  function onThumbs(records) {
    var renderer = thumbHost.querySelector(thumbSelector);
    if (!renderer) { thumbs = null; return; }
    var changes = records.filter(function (record) {
      return record.type === "attributes" && renderer.contains(record.target) &&
        record.oldValue !== record.target.getAttribute(record.attributeName) &&
        (record.target === renderer || record.target.matches("#button-shape-like button, #button-shape-dislike button"));
    });
    if (!changes.length && renderer === thumbs?.renderer) return;
    var info = playerInfo(), identity = account(), previous = thumbs;
    var buttonsOnly = changes.length && changes.every(function (r) { return r.attributeName === "aria-pressed"; });
    var bar = playerBarInfo(false, info, buttonsOnly);
    var status = bar.likeStatus;
    watchThumbs(info, bar, identity);
    if (!thumbs || previous !== thumbs || !changes.length || thumbs.status === status ||
        !["LIKE", "DISLIKE", "INDIFFERENT"].includes(status)) return;
    var initial = thumbs.status;
    thumbs.status = status;
    if (!initial) return;
    var requestedAt = Date.now();
    queueMicrotask(async function () {
      var intercepted = await window.__tcFetchHook?.matchesThumb?.(info.videoId, identity.brandId, status);
      if (poller.stopped || status !== previous.status || intercepted) return;
      window.postMessage({__tcCuration: {kind: "rate", phase: "thumb", likeStatus: status,
        videoId: info.videoId, ratingVideoId: bar.ratingVideoId, playlistId: info.playlist,
        brandKnown: true, brandId: identity.brandId, requestedAt: requestedAt}}, targetOrigin);
      sample();
    });
  }

  function reflectRating(videoId, brandId, status) {
    var info = playerInfo(), identity = account(), bar = playerBarInfo(false, info);
    watchThumbs(info, bar, identity);
    if (!thumbs || thumbs.video !== videoId || thumbs.brand !== brandId ||
        !["LIKE", "DISLIKE", "INDIFFERENT"].includes(status)) return;
    // The API has already saved this value. A click would toggle it or advance twice.
    var renderer = thumbs.renderer, controller = renderer.polymerController || renderer;
    thumbs.status = status;
    if (controller.data && typeof controller.set === "function") controller.set("data.likeStatus", status);
    if ("likeStatus" in controller) controller.likeStatus = status;
    renderer.setAttribute("like-status", status);
    renderer.querySelector("#button-shape-like button")?.setAttribute("aria-pressed", String(status === "LIKE"));
    renderer.querySelector("#button-shape-dislike button")?.setAttribute("aria-pressed", String(status === "DISLIKE"));
    sample();
  }
  function metadata(info, bar) {
    var md = navigator.mediaSession && navigator.mediaSession.metadata;
    var art = "";
    // A matching bar preserves album artwork and recording credits without relying on the image
    // URL to contain a video ID. MediaSession alone still needs an explicit matching video ID.
    if (info.videoId && md && md.artwork) {
      for (var i = md.artwork.length - 1; i >= 0; i--) {
        try {
          var u = new URL(md.artwork[i].src);
          var match = /\/vi(?:_webp)?\/([^/]+)/.exec(u.pathname);
          if (u.hostname.endsWith(".ytimg.com") && match && match[1] === info.videoId) {
            art = md.artwork[i].src;
            break;
          }
        } catch (e) {}
      }
    }
    if (info.videoId && bar.videoId === info.videoId && bar.title && bar.artist) {
      return { title: bar.title, artist: bar.artist,
               thumbnail: bar.thumbnail || art || info.thumbnail, verified: true };
    }
    return { title: (art && md.title) || info.title,
             artist: (art && md.artist) || info.artist, thumbnail: art || info.thumbnail,
             verified: !!(art && md.title && md.artist) };
  }
  function shuffleRepeat() {
    // Best-effort context; unknown stays "". Repeat mode is an attribute on the player bar. The
    // shuffle button carries NO state attribute (verified against the live DOM), so shuffle comes
    // from the app store instead: probe the queue state for a boolean shuffle-ish key rather than
    // pinning an exact internal name YTM could rename.
    var rep = "", shuf = "";
    try {
      var bar = document.querySelector("ytmusic-player-bar");
      rep = (bar && (bar.getAttribute("repeat-mode_") || bar.getAttribute("repeat-mode"))) || "";
    } catch (e) {}
    try {
      var app = document.querySelector("ytmusic-app");
      var st = app && app.store && app.store.getState && app.store.getState();
      var q = st && st.queue;
      if (q) {
        for (var k in q) {
          if (typeof q[k] === "boolean" && /shuffle/i.test(k)) { shuf = q[k] ? "true" : "false"; break; }
        }
      }
    } catch (e) {}
    return { repeat: rep, shuffle: shuf };
  }
  function post(kind, extra) {
    try {
      var sr = shuffleRepeat();
      var identity = account();
      var video = nativeVideo();
      var base = { kind: kind, videoId: last.videoId, position: last.position,
                   duration: last.duration, playlist: last.playlist,
                   shuffle: sr.shuffle, repeat: sr.repeat,
                   paused: !video || !!(video.paused || video.ended), muted: !!video && (video.muted || video.volume === 0),
                   ended: (!!video && video.ended === true || last.ended === true) && !adPlaying(),
                   volume: video ? video.volume : null,
                   listeningId: listening.id,
                   brandId: identity.brandId, brandKnown: identity.brandKnown };
      if (extra) { for (var k in extra) base[k] = extra[k]; }
      window.postMessage({ __tcSensorVersion: SENSOR_VERSION, __tcPlayer: base }, targetOrigin);
    } catch (e) {}
  }
  function observe(v) {
    var info = playerInfo();
    if (!info.videoId) return info;
    if (last.videoId && info.videoId !== last.videoId) {
      // Preserve the old queue as well as its last position when reporting the exit.
      reportListening();
      post("track_exit", {});
    }
    measureListening(v, info);
    if (info.videoId !== last.videoId) {
      lastTickAt = 0;
      lastEndedKey = "";
    }
    last = { videoId: info.videoId, playlist: info.playlist,
             outputObserved: last.videoId === info.videoId && last.outputObserved,
             ended: info.ended === true && !info.bindingConflict && !adPlaying() &&
               last.videoId === info.videoId && last.outputObserved === true,
             furthestPosition: last.videoId === info.videoId && last.furthestPosition != null
               ? Math.max(last.furthestPosition, info.position ?? 0) : info.position,
             position: (v && v.currentTime) || 0, duration: (v && v.duration) || 0 };
    return info;
  }
  function reportStart(v, info, at, source) {
    if (!v || v.paused || v.ended || info.ended || v.muted || v.volume === 0) {
      startedTrack = null;
      return;
    }
    if (!info.videoId || !info.playlist || info.bindingConflict || adPlaying() || v.seeking) return;
    var key = info.videoId + ":" + info.playlist;
    if (key === startedTrack || !account().brandKnown) return;
    // A queue label can change during an uninterrupted song. A trusted playing
    // event and a reset of the same song's player clock establish a new start.
    var newQueueStart = source === "media-event" && startedTrack &&
      startedTrack !== key && last.videoId === info.videoId &&
      info.position != null && last.furthestPosition != null &&
      info.position + 0.1 < last.furthestPosition;
    if (newQueueStart) {
      reportListening();
      listening.key = null;
      measureListening(v, info);
      last.furthestPosition = info.position;
    }
    startedTrack = key;
    post("native-playing", {videoId: info.videoId, playlist: info.playlist,
      playingAt: at, playingSource: source, newQueueStart: !!newQueueStart});
  }
  function onPlaying(event) {
    if (!event.isTrusted || poller.stopped || event.target !== nativeVideo()) return;
    var at = Date.now();
    var info = playerInfo();
    measureListening(event.target, info);
    reportStart(event.target, info, at, "media-event");
  }
  function unbindVideo() {
    bindings.forEach(function (b) { boundVideo.removeEventListener(b.event, b.handler); });
    bindings = [];
    boundVideo = null;
  }
  function emitPlaybackEnded(videoId, playlist, outputEnded, queueItem) {
    if (!videoId || adPlaying()) return;
    var key = videoId + ":" + (playlist || "");
    if (key === lastEndedKey) return;
    lastEndedKey = key;
    post("playback_ended", {
      videoId: videoId,
      playlist: playlist || "",
      outputEnded: !!outputEnded,
      queueItem: queueItem || null,
    });
  }
  function handleVideoEnded(v, nativeEvent) {
    if (poller.stopped || !v || v !== nativeVideo()) return;
    var info = playerInfo();
    var videoId = last.videoId || info.videoId;
    if (!videoId) return;
    var playlist = last.videoId ? last.playlist : info.playlist;
    measureListening(v, {videoId: videoId, ended: true}, true);
    reportListening();
    last.position = v.currentTime || last.position;
    last.duration = v.duration || last.duration;
    // A poll can see video.ended before this event is delivered. Completion
    // belongs to the output we observed, not its readiness after it stopped.
    var outputEnded = nativeEvent?.isTrusted === true && last.outputObserved && !adPlaying();
    post("ended", {outputEnded: outputEnded});
    emitPlaybackEnded(videoId, playlist, outputEnded, info.queueItem);
    if (outputEnded) {
      last.outputObserved = false;
      if (startedTrack === videoId + ":" + playlist) startedTrack = null;
      last.furthestPosition = null;
    }
  }
  function bindVideo(v) {
    if (v === boundVideo) return;
    unbindVideo();
    if (!v) return;
    boundVideo = v;
    function listen(event, kind, extra) {
      var handler = function (nativeEvent) {
        if (poller.stopped || v !== boundVideo || v !== nativeVideo()) return;
        // YTM's own ended listener can already have advanced its API to the next song. Finish
        // the observed track before a later play event/poll adopts that new identity.
        if (event === "ended") {
          handleVideoEnded(v, nativeEvent);
          return;
        }
        // Media events can happen between polls; sample their actual identity and position.
        if (observe(v).videoId) {
          reportListening();
          post(kind, extra());
        }
      };
      v.addEventListener(event, handler);
      bindings.push({ event: event, handler: handler });
    }
    listen("ended", "ended", function () { return {}; });
    listen("pause", "state", function () { return { state: "paused" }; });
    listen("play", "state", function () { return { state: "playing" }; });
    listen("volumechange", "volume", function () { return { volume: v.muted ? 0 : v.volume }; });
    // These events update the measurement boundary without adding raw evidence
    // rows or interpreting listening as a skip/completion.
    ['seeking', 'seeked', 'waiting', 'playing', 'ratechange'].forEach(function (event) {
      var handler = function () {
        if (poller.stopped || v !== boundVideo || v !== nativeVideo()) return;
        measureListening(v, playerInfo());
        reportListening();
      };
      v.addEventListener(event, handler);
      bindings.push({event: event, handler: handler});
    });
  }

  function sample(probeId) {
    if (poller.stopped) return;
    try {
      var v = nativeVideo();
      bindVideo(v);
      var info = observe(v);
      var now = Date.now();
      var ended = !adPlaying() && !info.bindingConflict &&
        (last.ended === true || !!v && v.ended === true);
      var outputReady = !!(info.videoId && !info.bindingConflict && v && v.readyState >= 2 &&
                           !v.error && !info.playbackFailure && !ended && !v.seeking && !adPlaying());
      var playbackFailure = info.playbackFailure;
      if (v?.error?.code === 3) playbackFailure = 'media_decode';
      if (v?.error?.code === 4) playbackFailure = 'media_unsupported';
      if (!info.videoId || info.bindingConflict || adPlaying() || outputReady) playbackFailure = undefined;
      if (outputReady) {
        last.outputObserved = true;
        if (!v.paused) lastEndedKey = "";
      }
      if (ended && info.videoId) {
        emitPlaybackEnded(info.videoId, info.playlist, last.outputObserved, info.queueItem);
      }
      // A document-idle sensor can miss the event on a fast navigation.
      if (!v || v.paused || v.readyState >= 3 && !v.seeking && v.currentTime > 0) {
        reportStart(v, info, now, "media-sample");
      }
      if (info.videoId && v && !v.paused && !ended && !v.muted && v.volume !== 0 && now - lastTickAt >= TICK_MS) {
        lastTickAt = now;
        post("tick", {});
      }
      var bar = playerBarInfo(probeId !== undefined, info);
      var meta = metadata(info, bar), identity = account();
      watchThumbs(info, bar, identity);
      // Send account availability even before the player is ready, so DOM fallback can safely
      // attribute a play without borrowing identity from a previous track.
      reportListening();
      // A missing or changing Music queue must never suppress player presence.
      var correctingQueue = false;
      try {
        correctingQueue = window.__tcRadioSession?.checkAdvance?.({
          videoId: info.videoId, outputReady, paused: !v || v.paused,
          brandKnown: identity.brandKnown, brandId: identity.brandId,
        });
      } catch (_) {}
      window.postMessage({ __tcSensorVersion: SENSOR_VERSION, __tcSensorRevision: SENSOR_REVISION,
                           __tcSensorProbeId: probeId,
                           __tcNow: { title: meta.title, artist: meta.artist, thumbnail: meta.thumbnail,
                                      metadataVerified: meta.verified,
                                      videoVerified: !!info.videoId,
                                      outputReady: outputReady,
                                      correctingQueue: correctingQueue === true,
                                      playbackFailure: playbackFailure,
                                      videoId: info.videoId, playlist: info.playlist, queueItem: info.queueItem,
                                      listeningId: listening.id,
                                      bindingConflict: !!info.bindingConflict,
                                      // Each presence heartbeat anchors the app's local progress clock.
                                      position: info.position, duration: info.duration,
                                      durationVideoId: info.durationVideoId,
                                      playerBar: bar,
                                      brandId: identity.brandId, brandKnown: identity.brandKnown,
                                      paused: !v || !!(v.paused || ended),
                                      ended: ended,
                                      muted: !!v && (v.muted || v.volume === 0) } }, targetOrigin);
      poller.lastSampleAt = Date.now();
    } catch (e) {}
  }
  function onProbe(ev) {
    var probe = ev.source === window && ev.origin === targetOrigin && ev.data && ev.data.__tcSensorProbe;
    if (probe && probe.version === SENSOR_VERSION) sample(probe.id);
  }
  function onNext(ev) {
    // Observe real native button intent. App controls send their own explicit
    // request in content.js; synthetic queue repair clicks are not user input.
    if (poller.stopped || !ev.isTrusted) return;
    var control = document.querySelector("ytmusic-player-bar .next-button");
    var path = ev.composedPath ? ev.composedPath() : [];
    if (!control || (!control.contains(ev.target) && path.indexOf(control) < 0)) return;
    var button = control.querySelector("button") || control;
    if (control.disabled || button.disabled || control.getAttribute("aria-disabled") === "true" ||
        button.getAttribute("aria-disabled") === "true") return;
    var v = nativeVideo();
    if (observe(v).videoId) {
      post("next", {});
      window.__tcRadioSession?.nativeNext?.();
    }
  }
  function periodicSample() {
    if (typeof document !== "undefined" && document.hidden) {
      var v = nativeVideo();
      var info = playerInfo();
      if (!v || (v.paused && !v.ended && !info.ended)) return;
    }
    sample();
  }
  function onVisibility() {
    if (typeof document !== "undefined" && !document.hidden && !poller.stopped) sample();
  }
  var timer = setInterval(periodicSample, 2000);
  window.addEventListener("message", onProbe);
  window.addEventListener("click", onNext, true);
  window.addEventListener("playing", onPlaying, true);
  if (typeof document !== "undefined" && document.addEventListener) {
    document.addEventListener("visibilitychange", onVisibility);
  }
  // Future updates can replace this sensor without reloading a tab or leaving duplicate listeners.
  // A legacy boolean marker cannot stop its old interval; content.js ignores its unversioned frames.
  var poller = window.__tcNowPoller = { version: SENSOR_VERSION, revision: SENSOR_REVISION,
    reflectRating: reflectRating,
    listening: listening,
    onEnded: function (nativeEvent) { handleVideoEnded(nativeVideo(), nativeEvent); },
    lastSampleAt: null, stopped: false, stop: function () {
    poller.stopped = true;
    thumbObserver?.disconnect();
    clearInterval(timer);
    window.removeEventListener("message", onProbe);
    window.removeEventListener("click", onNext, true);
    window.removeEventListener("playing", onPlaying, true);
    if (typeof document !== "undefined" && document.removeEventListener) {
      document.removeEventListener("visibilitychange", onVisibility);
    }
    unbindVideo();
  } };
  sample(); // Reinjection can prove MAIN health immediately, before its first periodic tick.
})();
