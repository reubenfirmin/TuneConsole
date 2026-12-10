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
