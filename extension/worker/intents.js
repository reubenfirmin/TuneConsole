// A small retained latest-intent slot. Each owner supplies its own completion
// predicate; this module only owns persistence, supersession and bounded attempts.
// Playlist membership remains owned by worker/playlists.js, not these slots.
function createRetainedIntent({key, apply, warn = () => {}, lifetimeMs = 120000,
    retryMs = 3000, timeoutMs = 5000}) {
  let desired = null, loading, running, timer;
  let writes = Promise.resolve();
  const storage = chrome.storage?.local;

  function load() {
    return loading ||= (async () => {
      try {
        const saved = (await storage?.get(key))?.[key];
        if (saved?.frame && Number.isFinite(saved.expiresAt)) desired = saved;
      } catch (error) { warn('Intent restore failed', key, error); }
    })();
  }

  function save() {
    const snapshot = desired ? {...desired, state: {...desired.state}} : null;
    writes = writes.catch(() => {}).then(() => storage?.set({[key]: snapshot}));
    return writes.catch(error => warn('Intent save failed', key, error));
  }

  async function cancel() {
    await load();
    desired = null;
    clearTimeout(timer);
    return save();
  }

  async function tick({resetBackoff = false} = {}) {
    await load();
    const job = desired;
    if (!job) return {ok: false};
    if (Date.now() >= job.expiresAt) { await cancel(); return {ok: false, expired: true}; }
    if (resetBackoff) job.attempts = 0;
    if (running?.job === job) return running.promise;
    clearTimeout(timer);
    const current = () => desired === job && Date.now() < job.expiresAt;
    const checkpoint = async state => {
      if (!current()) return false;
      Object.assign(job.state, state);
      await save();
      return current();
    };
    const attempt = async () => {
      let deadline;
      let result;
      try {
        result = await Promise.race([
          Promise.resolve().then(() => apply(job.frame, {current, checkpoint, state: job.state})),
          new Promise(resolve => { deadline = setTimeout(() => resolve({ok: false}), timeoutMs); }),
        ]);
      } catch (error) { result = {ok: false}; warn('Intent attempt failed', key, error); }
      finally { clearTimeout(deadline); }
      if (desired === job) {
        if (result?.done || Date.now() >= job.expiresAt) {
          desired = null;
          await save();
        } else {
          const index = job.attempts || 0;
          job.attempts = index + 1;
          const delay = typeof retryMs === 'function' ? retryMs(index) : retryMs;
          timer = setTimeout(() => void tick(), Math.min(Math.max(0, delay), job.expiresAt - Date.now()));
        }
      }
      return result || {ok: false};
    };
    const operation = {job};
    running = operation;
    operation.promise = attempt().finally(() => { if (running === operation) running = null; });
    return operation.promise;
  }

  async function stage(frame) {
    await load();
    desired = {frame, state: {}, attempts: 0, expiresAt: Date.now() + lifetimeMs};
    clearTimeout(timer);
    await save();
  }

  async function set(frame) {
    await stage(frame);
    return tick();
  }

  async function activeFrame() {
    await load();
    return desired && Date.now() < desired.expiresAt ? desired.frame : null;
  }

  return {set, stage, tick, cancel, activeFrame};
}
