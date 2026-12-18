// Runs in the PAGE's main world at document_start, so it wraps window.fetch BEFORE YouTube Music's
// own scripts capture a reference. #91: a read-only observer for a small allowlist of curation
// endpoints (likes, playlist edits, library feedback, subscriptions, share intent). It never
// alters, blocks, or reorders requests, and it fails open: any error means a lost observation,
// never a broken page. Ratings include the fetch outcome; other events are raw request intent.
(function () {
  var REVISION = 5;
  var previous = window.__tcFetchHook;
  if (previous && previous.revision >= REVISION && !previous.stopped) return;
  if (previous && typeof previous.stop === "function") previous.stop();
  var orig = window.fetch;
  var xhrProto = typeof XMLHttpRequest !== "undefined" ? XMLHttpRequest.prototype : null;
  var origXhrOpen = xhrProto && xhrProto.open;
  var origXhrSend = xhrProto && xhrProto.send;
  var hook = window.__tcFetchHook = {revision: REVISION, stopped: false,
    stop: function () {
      hook.stopped = true;
      if (window.fetch === wrappedFetch) window.fetch = orig;
      if (xhrProto && origXhrOpen && xhrProto.open === wrappedXhrOpen) xhrProto.open = origXhrOpen;
      if (xhrProto && origXhrSend && xhrProto.send === wrappedXhrSend) xhrProto.send = origXhrSend;
    }};

  var PATTERNS = [
    { re: /\/youtubei\/v1\/like\/(like|removelike|dislike)([?/]|$)/, kind: "rate" },
    { re: /\/youtubei\/v1\/browse\/edit_playlist([?/]|$)/, kind: "playlist_edit" },
    { re: /\/youtubei\/v1\/feedback([?/]|$)/, kind: "feedback" },
    { re: /\/youtubei\/v1\/subscription\/(subscribe|unsubscribe)([?/]|$)/, kind: "subscription" },
    { re: /\/youtubei\/v1\/share\/get_share_panel([?/]|$)/, kind: "share_intent" }
  ];
  var BODY_CAP = 4096;
  var ID_CAP = 128;

  function account() {
    try {
      var cfg = window.ytcfg;
      if (cfg && cfg.get) {
        var delegated = cfg.get("DELEGATED_SESSION_ID");
        if ((typeof delegated === "string" && delegated) || cfg.get("LOGGED_IN") === true)
          return {brandKnown: true, brandId: delegated || ""};
      }
    } catch (e) {}
    return {brandKnown: false, brandId: ""};
  }

  function matchUrl(url) {
    for (var i = 0; i < PATTERNS.length; i++) {
      if (PATTERNS[i].re.test(url)) return PATTERNS[i].kind;
    }
    return null;
  }

  function readBody(raw, request) {
    try {
      if (typeof raw === "string") return Promise.resolve(raw);
      if (typeof URLSearchParams !== "undefined" && raw instanceof URLSearchParams) return Promise.resolve(raw.toString());
      if (raw && typeof raw.text === "function") return raw.text().catch(function () { return ""; });
      if (typeof TextDecoder !== "undefined" && typeof ArrayBuffer !== "undefined" &&
          (ArrayBuffer.isView(raw) || raw instanceof ArrayBuffer)) {
        return Promise.resolve(new TextDecoder().decode(raw));
      }
      if (request && typeof request.clone === "function") {
        return request.clone().text().catch(function () { return ""; });
      }
    } catch (e) {}
    return Promise.resolve("");
  }

  function extractTarget(kind, text) {
    if (!text || (kind !== "rate" && kind !== "playlist_edit")) return {};
    try {
      var data = JSON.parse(text);
      if (!data || typeof data !== "object") return {};
      var extra = {};
      if (kind === "rate") {
        var target = data.target && typeof data.target === "object" ? data.target : null;
        if (target && typeof target.videoId === "string" && target.videoId) extra.videoId = target.videoId.slice(0, ID_CAP);
        if (target && typeof target.playlistId === "string" && target.playlistId) extra.playlistId = target.playlistId.slice(0, ID_CAP);
      } else if (kind === "playlist_edit") {
        if (typeof data.playlistId === "string" && data.playlistId) extra.playlistId = data.playlistId.slice(0, ID_CAP);
        var actions = Array.isArray(data.actions) ? data.actions : [];
        for (var i = 0; i < actions.length; i++) {
          var item = actions[i] && (actions[i].addedVideoId || actions[i].removedVideoId);
          if (typeof item === "string" && item) {
            extra.videoId = item.slice(0, ID_CAP);
            break;
          }
        }
      }
      return extra;
    } catch (e) {
      return {};
    }
  }

  function emitCuration(observation, bodyReady, outcome) {
    if (!observation || hook.stopped) return;
    var request = ratingRequests.get(observation);
    if (request) request.settledAt = Date.now();
    bodyReady.then(function (body) {
      try {
        if (hook.stopped) return;
        var text = typeof body === "string" ? body : "";
        var targetOrigin = typeof location !== "undefined" && location.origin ? location.origin : "https://music.youtube.com";
        window.postMessage({__tcCuration: Object.assign({}, observation, outcome,
          observation.kind === "rate" ? {} : extractTarget(observation.kind, text),
          {body: text.slice(0, BODY_CAP)})}, targetOrigin);
      } catch (e) {}
    }).catch(function () {});
  }

  // A matching request owns its outcome, even if Music changes the thumbs
  // optimistically. Leave changes without an observable request to the player.
  var ratingRequests = new Map();
  function watchRating(observation, bodyReady) {
    if (observation.kind !== "rate") return;
    var action = observation.url.split("/").filter(Boolean).pop();
    var status = {like: "LIKE", dislike: "DISLIKE", removelike: "INDIFFERENT"}[action];
    // Request.clone().text() can still be reading when the buttons change.
    var target = bodyReady.then(function (body) {
      Object.assign(observation, extractTarget("rate", body));
      return observation.videoId;
    }).catch(function () {});
    for (var [item, request] of ratingRequests) {
      if (request.settledAt && Date.now() - request.settledAt >= 1000) ratingRequests.delete(item);
    }
    ratingRequests.set(observation, {status: status, target: target});
  }
  hook.matchesThumb = async function (video, brand, status) {
    for (var [item, request] of ratingRequests) {
      if (!item.brandKnown || item.brandId !== brand || request.status !== status ||
          (request.settledAt && Date.now() - request.settledAt >= 1000)) continue;
      if (await request.target !== video) continue;
      ratingRequests.delete(item);
      return true;
    }
    return false;
  };

  function buildObservation(url) {
    var kind = matchUrl(url);
    if (!kind) return null;
    // Snapshot identity before async request/result waits: an account switch
    // cannot retag a request that is already in flight.
    var observation = Object.assign({kind: kind, url: url.split("?")[0], href: location.href}, account());
    if (observation.kind === "rate") observation.requestedAt = Date.now();
    return observation;
  }

  function wrappedFetch(input, init) {
    if (hook.stopped) return orig.apply(this, arguments);
    var observation = null;
    var bodyReady = Promise.resolve("");
    try {
      var url = typeof input === "string" ? input : ((input && (input.url || input.href)) || "");
      observation = buildObservation(url);
      if (observation) {
        bodyReady = readBody(init && init.body !== undefined ? init.body : undefined,
          init && init.body !== undefined ? null : input);
        watchRating(observation, bodyReady);
      }
    } catch (e) {}
    if (observation && observation.kind !== "rate") emitCuration(observation, bodyReady, {phase: "intent"});
    var result;
    try { result = orig.apply(this, arguments); }
    catch (error) {
      if (observation && observation.kind === "rate")
        emitCuration(observation, bodyReady, {phase: "settled", success: false, httpStatus: 0, error: String(error)});
      throw error;
    }
    if (observation && observation.kind === "rate") {
      // Observe a separate branch, returning the exact promise/response/rejection to the page.
      Promise.resolve(result).then(function (response) {
        emitCuration(observation, bodyReady, {phase: "settled", success: response.ok === true, httpStatus: response.status});
      }, function (error) {
        emitCuration(observation, bodyReady, {phase: "settled", success: false, httpStatus: 0, error: String(error)});
      }).catch(function () {});
    }
    return result;
  }
  window.fetch = wrappedFetch;

  var xhrUrls = typeof WeakMap !== "undefined" ? new WeakMap() : null;
  function wrappedXhrOpen(method, url) {
    try {
      if (!hook.stopped && xhrUrls) xhrUrls.set(this, typeof url === "string" ? url : String(url || ""));
    } catch (e) {}
    return origXhrOpen.apply(this, arguments);
  }
  function wrappedXhrSend(body) {
    if (!hook.stopped) {
      try {
        var url = xhrUrls ? (xhrUrls.get(this) || "") : "";
        var observation = buildObservation(url);
        if (observation) {
          var bodyReady = readBody(body, null);
          watchRating(observation, bodyReady);
          if (observation.kind !== "rate") {
            emitCuration(observation, bodyReady, {phase: "intent"});
          } else if (typeof this.addEventListener === "function") {
            var xhr = this;
            this.addEventListener("loadend", function onLoadEnd() {
              try {
                var status = typeof xhr.status === "number" ? xhr.status : 0;
                emitCuration(observation, bodyReady, Object.assign(
                  {phase: "settled", success: status >= 200 && status < 300, httpStatus: status},
                  status === 0 ? {error: "network error"} : {}));
              } catch (e) {}
            }, {once: true});
          }
        }
      } catch (e) {}
    }
    return origXhrSend.apply(this, arguments);
  }
  if (xhrProto && origXhrOpen && origXhrSend) {
    xhrProto.open = wrappedXhrOpen;
    xhrProto.send = wrappedXhrSend;
  }
})();
