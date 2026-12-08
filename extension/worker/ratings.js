// Reconcile one saved desired rating. Only an explicit rejection before a click is retryable.
function createNativeRatings({pickTab, sensors}) {
  let current = null, serial = 0;
  const desiredStates = new Set(["LIKE", "DISLIKE", "INDIFFERENT"]);

  // Execution and bounded recovery belong to Chrome. No pending/completion
  // receipt goes back to the app or gates its saved rating and queue work.
  function finish(job, state) {
    if (current !== job) return;
    current = null;
    clearTimeout(job.timer);
    if (state !== "recovered" && job.delivering && job.tabId != null) {
      // Also invalidate a probe already awaiting its MAIN reply in this receiver.
      chrome.tabs.sendMessage(job.tabId, {type: "cancel-rating", ratingId: job.message.ratingId}).catch(() => {});
    }
  }

  function valid(job) { return current === job && Date.now() < job.message.expiresAt; }

  async function attempt(job) {
    if (!valid(job)) return {ok: false, error: "Native rating deadline expired"};
    // Probe both implementation revisions before delivery. A healthy old receiver must never
    // receive a command whose cancellation/deadline semantics it does not implement.
    let health = await sensors.ping(job.tabId, true, {nativeRating: true});
    if (!valid(job)) return {ok: false, error: "Native rating cancelled or expired"};
    if (!health.ok && !job.reinjected) {
      job.reinjected = true;
      await sensors.inject(job.tabId);
      if (!valid(job)) return {ok: false, error: "Native rating cancelled or expired"};
      health = await sensors.ping(job.tabId, true, {nativeRating: true});
    }
    if (!valid(job)) return {ok: false, error: "Native rating cancelled or expired"};
    if (!health.ok) return {ok: false, retryable: !health.outdatedReceiver,
      error: health.error, diagnostics: {receiverRevision: health.reply?.receiverRevision ?? null,
        mainVersion: health.reply?.mainVersion ?? null, mainRevision: health.reply?.mainRevision ?? null,
        mainAgeMs: health.reply?.mainAgeMs ?? null}};
    try {
      job.delivering = true;
      return await chrome.tabs.sendMessage(job.tabId, job.message) ||
        {ok: false, error: "Native rating reply missing; delivery is uncertain"};
    } catch (e) {
      // A missing receiver proves no delivery. A lost reply does not prove no click.
      return {ok: false, retryable: isMissingReceiver(e), error: String(e).slice(0, 500)};
    } finally { job.delivering = false; }
  }

  function schedule(job) {
    const delay = Math.min(2000, 250 * 2 ** (job.attempts - 1), job.message.expiresAt - Date.now());
    job.timer = setTimeout(() => recover(job), Math.max(0, delay));
  }

  async function recover(job) {
    if (current !== job) return;
    if (!valid(job)) { finish(job, "failed"); return; }
    // A suspended page can leave sendMessage unresolved. End recovery on time even while
    // awaiting it; the receiver independently rejects any late probe before clicking.
    job.timer = setTimeout(() => finish(job, "failed"),
      job.message.expiresAt - Date.now());
    let result;
    try { job.attempts += 1; result = await attempt(job); }
    catch (e) { result = {ok: false, error: String(e).slice(0, 500)}; }
    if (current !== job) return;
    clearTimeout(job.timer);
    if (result.ok) finish(job, "recovered");
    else if (!result.retryable) finish(job, "failed");
    else schedule(job);
  }

  async function rate(action, videoId, likeStatus, skip = false, brandId) {
    if (current) finish(current, "cancelled");
    const started = Date.now();
    const job = current = {attempts: 1, reinjected: false,
      message: {type: "rate", action, videoId, likeStatus, skip, brandId,
        ratingId: `${started}-${++serial}`, expiresAt: started + 30000}};
    let result;
    try {
      const tab = await pickTab();
      if (current !== job) return {ok: true, superseded: true};
      job.tabId = tab?.id;
      result = !videoId ? {ok: false, error: "Displayed song is missing"}
        : !tab ? {ok: false, error: "No music player is available"} : await attempt(job);
    } catch (e) { result = {ok: false, error: String(e).slice(0, 500)}; }
    if (current !== job) return {ok: true, superseded: true};
    if (result.retryable && !skip && typeof brandId === "string" && desiredStates.has(likeStatus) && valid(job)) {
      schedule(job);
      return {ok: true, pending: true};
    }
    finish(job, result.ok ? "recovered" : "failed");
    return result;
  }

  function observe(msg, tabId) {
    const job = current;
    // track_exit/ended events can describe the preceding song. Only a current snapshot
    // establishes that playback/account moved away from this job's target.
    if (!job || job.tabId !== tabId || !["play", "now-heartbeat"].includes(msg.type)) return;
    if ((msg.videoId && msg.videoId !== job.message.videoId) ||
        (msg.brandKnown && typeof job.message.brandId === "string" && msg.brandId !== job.message.brandId)) {
      finish(job, "cancelled");
    }
  }

  return {rate, observe, removed(tabId) {
    if (current?.tabId === tabId) finish(current, "cancelled");
  }};
}

// Asynchronous YouTube rating requirements belong to the browser. Newer clicks
// for the same account and song supersede older queued states; nothing replies
// to the app.
function createSongRatings({requests, origin, warn = () => {}, report = () => false,
    maxAttempts = 12, lifetimeMs = 3600000, baseRetryMs = 5000, maxRetryMs = 60000}) {
  const storageKey = "song-ratings";
  const MAX_REPORTED = 256;
  const endpoints = {LIKE: "like/like", DISLIKE: "like/dislike", INDIFFERENT: "like/removelike"};
  const jobs = new Map();
  const reported = new Map();
  let loaded, running, timer, saving = Promise.resolve();

  function note(job, error) {
    const message = String(error?.message || error || "").slice(0, 200);
    if (reported.get(job.key) === message) return;
    reported.delete(job.key);
    while (reported.size >= MAX_REPORTED) reported.delete(reported.keys().next().value);
    reported.set(job.key, message);
    report({type: "queue-report", area: "song-ratings", videoId: String(job.videoId).slice(0, 64),
      rating: job.rating, error: message, pending: jobs.size});
  }

  function finishJob(job) {
    jobs.delete(job.key);
    reported.delete(job.key);
  }

  function expired(job, now) {
    return (job.attempts || 0) >= maxAttempts || (Number.isFinite(job.expiresAt) && now >= job.expiresAt);
  }

  function retryDelay() {
    let minAttempts = Infinity;
    for (const job of jobs.values()) minAttempts = Math.min(minAttempts, Math.max(0, (job.attempts || 1) - 1));
    const step = Number.isFinite(minAttempts) ? Math.min(minAttempts, 4) : 0;
    return Math.min(maxRetryMs, baseRetryMs * (2 ** step));
  }

  function load() {
    return loaded ||= chrome.storage.local.get(storageKey).then(saved => {
      for (const job of saved[storageKey] || []) jobs.set(job.key, job);
    });
  }

  function save() {
    const snapshot = [...jobs.values()].map(job => structuredClone(job));
    const result = saving.catch(() => {}).then(() => chrome.storage.local.set({[storageKey]: snapshot}));
    saving = result;
    return result;
  }

  async function apply(job) {
    const endpoint = endpoints[job.rating];
    const reply = await requests.handle({
      method: "POST",
      timeoutMs: 15000,
      url: `${origin}/youtubei/v1/${endpoint}`,
      body: {target: {videoId: job.videoId}, context: structuredClone(job.context)},
    });
    if (reply.status !== 200) throw Error("Rating request unavailable");
    const data = JSON.parse(reply.body);
    if (!data || data.error || data.responseContext?.mainAppWebResponseContext?.loggedOut === true)
      throw Error("Rating response unavailable");
    if (jobs.get(job.key) === job) {
      finishJob(job);
      await save();
    }
  }

  function tick() {
    if (running) return running;
    clearTimeout(timer);
    running = (async () => {
      await load();
      let dirty = false;
      for (const job of [...jobs.values()]) {
        if (jobs.get(job.key) !== job) continue;
        if (expired(job, Date.now())) {
          note(job, "Song rating expired");
          finishJob(job);
          dirty = true;
          continue;
        }
        try { await apply(job); }
        catch (error) {
          note(job, error);
          warn("Song rating remains pending");
          if (jobs.get(job.key) === job) {
            job.attempts = (job.attempts || 0) + 1;
            if (!Number.isFinite(job.expiresAt)) job.expiresAt = Date.now() + lifetimeMs;
            if (expired(job, Date.now())) {
              note(job, "Song rating expired");
              finishJob(job);
            }
            dirty = true;
          }
        }
      }
      if (dirty) await save();
    })().catch(() => warn("Song ratings unavailable")).finally(() => {
      running = null;
      if (jobs.size) timer = setTimeout(tick, retryDelay());
    });
    return running;
  }

  async function rate(frame) {
    if (typeof frame.videoId !== "string" || !frame.videoId || !endpoints[frame.rating] || !frame.context?.client)
      throw Error("Invalid song rating requirement");
    await load();
    const key = JSON.stringify([frame.context.user?.onBehalfOfUser || "", frame.videoId]);
    jobs.set(key, {key, videoId: frame.videoId, rating: frame.rating, context: structuredClone(frame.context),
      attempts: 0, expiresAt: Date.now() + lifetimeMs});
    await save();
    void tick();
  }

  return {rate, tick};
}
