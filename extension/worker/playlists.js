// Write-only playlist membership and sequence enforcement. No YouTube browse
// scraping or readback handshakes: adds capture returned setVideoId handles
// locally so subsequent removes and reorders work directly. Nothing replies to
// the app.
function createPlaylistRequirements({requests, origin, warn = () => {}, report = () => false,
    onReconciled = () => {}, onSettled = () => {},
    maxAttempts = 12, lifetimeMs = 3600000, baseRetryMs = 5000, maxRetryMs = 60000}) {
  const storageKey = 'playlist-requirements';
  const handlesKey = 'playlist-handles';
  const MAX_REPORTED = 256;
  const MAX_LEDGER = 128;
  const jobs = new Map();
  const ledger = new Map();
  let loaded, running, rescan = false, rescanAll = false, timer, saving = Promise.resolve();
  const reported = new Map();

  // Log-only diagnostic for the application log. The app never reads it to
  // decide, retry, complete or acknowledge anything.
  function note(job, stage, error) {
    const message = String(error?.message || error || '').slice(0, 200);
    const key = `${stage}:${message}`;
    if (reported.get(job.playlist) === key) return;
    reported.delete(job.playlist);
    while (reported.size >= MAX_REPORTED) reported.delete(reported.keys().next().value);
    reported.set(job.playlist, key);
    report({type: 'queue-report', area: 'playlist-requirements', playlist: String(job.playlist).slice(0, 64),
      stage, error: message, pending: job.items.length});
  }

  function setLedger(key, rows) {
    ledger.delete(key);
    while (ledger.size >= MAX_LEDGER) ledger.delete(ledger.keys().next().value);
    ledger.set(key, rows);
  }

  function finishJob(job) {
    jobs.delete(job.key);
    reported.delete(job.playlist);
  }

  function load() {
    return loaded ||= (async () => {
      const saved = await chrome.storage.local.get(storageKey);
      for (const job of saved[storageKey] || []) jobs.set(job.key, job);
      const savedHandles = await chrome.storage.local.get(handlesKey);
      for (const entry of savedHandles[handlesKey] || []) {
        if (typeof entry?.key === 'string' && Array.isArray(entry.rows)) {
          setLedger(entry.key, entry.rows);
        }
      }
    })();
  }

  function save() {
    const snapshot = [...jobs.values()].map(job => structuredClone(job));
    const handleSnapshot = [...ledger.entries()].map(([key, rows]) => ({key, rows: structuredClone(rows)}));
    // An earlier save must not overwrite a requirement received during a fetch.
    const result = saving.catch(() => {}).then(() => chrome.storage.local.set({
      [storageKey]: snapshot,
      [handlesKey]: handleSnapshot,
    }));
    saving = result;
    return result;
  }

  async function request(job, endpoint, body) {
    const context = structuredClone(job.context);
    const reply = await requests.handle({method: 'POST', timeoutMs: 15000, url: `${origin}/youtubei/v1/${endpoint}`,
      body: {...body, context}});
    if (reply.status !== 200) throw Error('Playlist request unavailable');
    const data = JSON.parse(reply.body);
    if (!data || data.error || data.responseContext?.mainAppWebResponseContext?.loggedOut === true)
      throw Error('Playlist response unavailable');
    return data;
  }

  function addedRowsFromResult(result, batch) {
    const raw = Array.isArray(result?.playlistEditResults) ? result.playlistEditResults : [];
    const extracted = raw
      .map(entry => entry?.playlistEditVideoAddedResultData)
      .filter(data => data && typeof data.setVideoId === 'string' && data.setVideoId);
    const used = new Set();
    return batch.map((item, idx) => {
      let matchIdx = -1;
      if (idx < extracted.length && !used.has(idx) &&
          (!extracted[idx].videoId || item.videoIds.includes(extracted[idx].videoId))) {
        matchIdx = idx;
      } else {
        matchIdx = extracted.findIndex((data, i) => !used.has(i) &&
          data.videoId && item.videoIds.includes(data.videoId));
      }
      if (matchIdx < 0 && idx < extracted.length && !used.has(idx)) matchIdx = idx;
      const hit = matchIdx >= 0 ? (used.add(matchIdx), extracted[matchIdx]) : null;
      const matchIds = [...new Set([...item.videoIds, item.videoId, ...(hit?.videoId ? [hit.videoId] : [])])];
      return {
        videoId: hit?.videoId || item.videoId,
        setVideoId: hit?.setVideoId || null,
        matchIds,
      };
    });
  }

  function matchExact(rows, desired) {
    const used = new Set();
    const matched = desired.map(item => {
      const idx = rows.findIndex((row, index) => !used.has(index) &&
        row.matchIds.some(video => item.videoIds.includes(video)));
      if (idx >= 0) {
        used.add(idx);
        return idx;
      }
      return -1;
    });
    const extras = rows.filter((_, index) => !used.has(index));
    const missing = desired.filter((_, index) => matched[index] < 0);
    return {matched, extras, missing};
  }

  async function applyExact(job) {
    let rows = structuredClone(ledger.get(job.key) || []);
    let {matched, extras, missing} = matchExact(rows, job.items);
    let mutated = false;
    let incomplete = false;

    // Phase 1: Remove known extras whose setVideoId handle we captured from prior adds.
    // Rows without a local handle (e.g. after reinstall) are skipped without reading YouTube.
    const removable = extras.filter(row => typeof row.setVideoId === 'string' && row.setVideoId);
    if (removable.length) {
      const removedHandles = new Set();
      for (let start = 0; start < removable.length; start += 100) {
        if (jobs.get(job.key) !== job) return;
        const batch = removable.slice(start, start + 100);
        try {
          const result = await request(job, 'browse/edit_playlist', {
            playlistId: job.playlist,
            actions: batch.map(row => ({
              action: 'ACTION_REMOVE_VIDEO', setVideoId: row.setVideoId,
              removedVideoId: row.videoId,
            })),
          });
          if (jobs.get(job.key) !== job) return;
          if (result.status === 'STATUS_SUCCEEDED') {
            mutated = true;
            for (const row of batch) removedHandles.add(row.setVideoId);
          } else if (batch.length > 1) {
            note(job, 'remove-rejected', result.status);
            for (const row of batch) {
              if (jobs.get(job.key) !== job) return;
              try {
                const single = await request(job, 'browse/edit_playlist', {
                  playlistId: job.playlist,
                  actions: [{action: 'ACTION_REMOVE_VIDEO', setVideoId: row.setVideoId, removedVideoId: row.videoId}],
                });
                if (jobs.get(job.key) !== job) return;
                if (single.status === 'STATUS_SUCCEEDED') mutated = true;
                else note(job, 'remove-rejected', single.status);
                removedHandles.add(row.setVideoId);
              } catch (error) {
                note(job, 'remove-failed', error);
                incomplete = true;
              }
            }
          } else {
            note(job, 'remove-rejected', result.status);
            removedHandles.add(batch[0].setVideoId);
          }
        } catch (error) {
          note(job, 'remove-failed', error);
          incomplete = true;
        }
      }
      if (removedHandles.size) {
        rows = rows.filter(row => !removedHandles.has(row.setVideoId));
        setLedger(job.key, rows);
        ({matched, extras, missing} = matchExact(rows, job.items));
      }
    }

    // Phase 2: Add missing recordings directly and capture returned setVideoId handles.
    if (missing.length) {
      // Never send DEDUPE_OPTION_SKIP: YouTube rejects duplicates on its own.
      const presentNow = new Set(rows.flatMap(row => row.matchIds));
      const addable = [];
      const seenAdd = new Set();
      for (const item of missing) {
        if (item.videoIds.some(video => presentNow.has(video)) || seenAdd.has(item.recordingId)) continue;
        seenAdd.add(item.recordingId);
        addable.push(item);
      }
      const size = job.single ? 1 : 100;
      for (let start = 0; start < addable.length; start += size) {
        if (jobs.get(job.key) !== job) return;
        const batch = addable.slice(start, start + size);
        try {
          const result = await request(job, 'browse/edit_playlist', {
            playlistId: job.playlist,
            actions: batch.map(item => ({action: 'ACTION_ADD_VIDEO', addedVideoId: item.videoId})),
          });
          if (jobs.get(job.key) !== job) return;
          if (result.status !== 'STATUS_SUCCEEDED') {
            note(job, 'add-rejected', result.status);
            job.single = true;
            if (batch.length > 1) {
              for (const item of batch) {
                if (jobs.get(job.key) !== job) return;
                try {
                  const singleResult = await request(job, 'browse/edit_playlist', {
                    playlistId: job.playlist,
                    actions: [{action: 'ACTION_ADD_VIDEO', addedVideoId: item.videoId}],
                  });
                  if (jobs.get(job.key) !== job) return;
                  if (singleResult.status === 'STATUS_SUCCEEDED') {
                    mutated = true;
                    rows.push(...addedRowsFromResult(singleResult, [item]));
                  } else {
                    // Explicit single-item STATUS_FAILED (e.g. seed already in playlist or unaddable):
                    // record without handle so we don't spin on duplicate rejections.
                    note(job, 'add-rejected', singleResult.status);
                    rows.push({videoId: item.videoId, setVideoId: null, matchIds: [...item.videoIds]});
                  }
                  setLedger(job.key, rows);
                } catch (error) {
                  note(job, 'add-failed', error);
                  warn('Playlist membership remains pending');
                  incomplete = true;
                }
              }
            } else {
              rows.push({videoId: batch[0].videoId, setVideoId: null, matchIds: [...batch[0].videoIds]});
              setLedger(job.key, rows);
            }
            continue;
          }
          mutated = true;
          rows.push(...addedRowsFromResult(result, batch));
          setLedger(job.key, rows);
        } catch (error) {
          note(job, 'add-failed', error);
          warn('Playlist membership remains pending');
          incomplete = true;
        }
      }
      if (incomplete) {
        await save();
        if (mutated) onReconciled(job.playlist);
        return;
      }
      ({matched, extras, missing} = matchExact(rows, job.items));
    }

    // Phase 3: Reorder matched entries that have known setVideoId handles.
    const matchedRows = matched.filter(idx => idx >= 0).map(idx => rows[idx]);
    const movableTarget = matchedRows.filter(row => typeof row.setVideoId === 'string' && row.setVideoId);
    if (!incomplete && movableTarget.length > 1) {
      const currentOrder = rows
        .filter(row => typeof row.setVideoId === 'string' && row.setVideoId)
        .map(row => row.setVideoId);
      const targetOrder = movableTarget.map(row => row.setVideoId);
      for (let i = targetOrder.length - 2; i >= 0; i--) {
        const curIdx = currentOrder.indexOf(targetOrder[i]);
        const succIdx = currentOrder.indexOf(targetOrder[i + 1]);
        if (curIdx < 0 || succIdx < 0 || curIdx === succIdx - 1) continue;
        if (jobs.get(job.key) !== job) return;
        try {
          const result = await request(job, 'browse/edit_playlist', {
            playlistId: job.playlist,
            actions: [{
              action: 'ACTION_MOVE_VIDEO_BEFORE',
              setVideoId: targetOrder[i],
              movedSetVideoIdSuccessor: targetOrder[i + 1],
            }],
          });
          if (jobs.get(job.key) !== job) return;
          if (result.status !== 'STATUS_SUCCEEDED') {
            note(job, 'move-rejected', result.status);
            break;
          }
          mutated = true;
          currentOrder.splice(curIdx, 1);
          currentOrder.splice(currentOrder.indexOf(targetOrder[i + 1]), 0, targetOrder[i]);
          const fromRow = rows.findIndex(r => r.setVideoId === targetOrder[i]);
          const [movedRow] = rows.splice(fromRow, 1);
          const toRow = rows.findIndex(r => r.setVideoId === targetOrder[i + 1]);
          rows.splice(toRow, 0, movedRow);
          setLedger(job.key, rows);
        } catch (error) {
          note(job, 'move-failed', error);
          incomplete = true;
          break;
        }
      }
    }

    if (incomplete) {
      await save();
      if (mutated) onReconciled(job.playlist);
      return;
    }
    const finished = jobs.get(job.key) === job;
    if (finished) finishJob(job);
    await save();
    if (mutated) onReconciled(job.playlist);
    else if (finished) onSettled(job.playlist);
  }

  async function apply(job) {
    if (job.exact === true) return applyExact(job);
    const rows = structuredClone(ledger.get(job.key) || []);
    const present = new Set(rows.flatMap(row => row.matchIds));
    // Skip recordings already recorded in our local ledger (including aliases).
    job.items = job.items.filter(item => !item.videoIds.some(video => present.has(video)));
    await save();
    const pending = [...job.items];
    const size = job.single ? 1 : 100;
    let mutated = false;
    for (let start = 0; start < pending.length; start += size) {
      const batch = pending.slice(start, start + size).filter(item =>
        job.items.some(current => current.recordingId === item.recordingId));
      if (!batch.length || jobs.get(job.key) !== job) continue;
      try {
        const result = await request(job, 'browse/edit_playlist', {playlistId: job.playlist,
          actions: batch.map(item => ({action: 'ACTION_ADD_VIDEO', addedVideoId: item.videoId}))});
        if (jobs.get(job.key) !== job) return;
        // Never send DEDUPE_OPTION_SKIP: that flag explicitly permits duplicates.
        if (result.status !== 'STATUS_SUCCEEDED') {
          note(job, 'add-rejected', result.status);
          job.single = true; // A rejected item must not block unrelated recordings.
          if (batch.length > 1) {
            for (const item of batch) {
              if (jobs.get(job.key) !== job) return;
              try {
                const singleResult = await request(job, 'browse/edit_playlist', {
                  playlistId: job.playlist,
                  actions: [{action: 'ACTION_ADD_VIDEO', addedVideoId: item.videoId}],
                });
                if (jobs.get(job.key) !== job) return;
                if (singleResult.status === 'STATUS_SUCCEEDED') {
                  mutated = true;
                  rows.push(...addedRowsFromResult(singleResult, [item]));
                } else {
                  note(job, 'add-rejected', singleResult.status);
                  rows.push({videoId: item.videoId, setVideoId: null, matchIds: [...item.videoIds]});
                }
                setLedger(job.key, rows);
                job.items = job.items.filter(current => current.recordingId !== item.recordingId);
                await save();
              } catch (error) {
                note(job, 'add-failed', error);
                warn('Playlist membership remains pending');
              }
            }
          } else {
            rows.push({videoId: batch[0].videoId, setVideoId: null, matchIds: [...batch[0].videoIds]});
            setLedger(job.key, rows);
            job.items = job.items.filter(current => current.recordingId !== batch[0].recordingId);
            await save();
          }
          continue;
        }
        mutated = true;
        rows.push(...addedRowsFromResult(result, batch));
        setLedger(job.key, rows);
        const done = new Set(batch.map(item => item.recordingId));
        job.items = job.items.filter(item => !done.has(item.recordingId));
        await save();
      } catch (error) {
        // A lost reply retains the requirement. A later pass retries the same
        // duplicate-rejecting add without ever scraping YouTube's playlist page.
        note(job, 'add-failed', error);
        warn('Playlist membership remains pending');
      }
    }
    const finished = jobs.get(job.key) === job && !job.items.length;
    if (finished) finishJob(job);
    await save();
    if (mutated) onReconciled(job.playlist);
    else if (finished) onSettled(job.playlist);
  }

  function expired(job, now) {
    return (job.attempts || 0) >= maxAttempts || (Number.isFinite(job.expiresAt) && now >= job.expiresAt);
  }

  function jobRetryDelay(job) {
    const step = Math.min(Math.max(0, (job.attempts || 1) - 1), 4);
    const base = job.exact === true ? Math.min(baseRetryMs, 1000) : baseRetryMs;
    return Math.min(maxRetryMs, base * (2 ** step));
  }

  function retryDelay(now = Date.now()) {
    let soonest = Infinity;
    for (const job of jobs.values()) {
      if (Number.isFinite(job.nextAttemptAt)) {
        soonest = Math.min(soonest, Math.max(0, job.nextAttemptAt - now));
      } else {
        soonest = Math.min(soonest, jobRetryDelay(job));
      }
    }
    return Number.isFinite(soonest) ? soonest : baseRetryMs;
  }

  function prioritizedJobs(dueOnly) {
    const now = Date.now();
    return [...jobs.values()]
      .filter(job => !dueOnly || !Number.isFinite(job.nextAttemptAt) || job.nextAttemptAt <= now)
      .sort((a, b) => {
        const exactDiff = (b.exact === true ? 1 : 0) - (a.exact === true ? 1 : 0);
        if (exactDiff) return exactDiff;
        const freshDiff = ((b.attempts || 0) === 0 ? 1 : 0) - ((a.attempts || 0) === 0 ? 1 : 0);
        return freshDiff;
      });
  }

  function hasPending(playlist) {
    if (typeof playlist !== 'string' || !playlist) return false;
    for (const job of jobs.values()) {
      if (job.exact === true && job.playlist === playlist && (job.attempts || 0) === 0) return true;
    }
    return false;
  }

  function tick({dueOnly = false} = {}) {
    if (running) {
      rescan = true;
      if (!dueOnly) rescanAll = true;
      return running;
    }
    clearTimeout(timer);
    running = (async () => {
      await load();
      let dirty = false;
      for (const job of prioritizedJobs(dueOnly)) {
        if (rescan && !job.exact && [...jobs.values()].some(other => other.exact === true)) break;
        if (jobs.get(job.key) !== job) continue;
        if (expired(job, Date.now())) {
          note(job, 'expired', 'Playlist requirement expired');
          finishJob(job);
          dirty = true;
          continue;
        }
        try { await apply(job); }
        catch (_) { warn('Playlist membership remains pending'); }
        if (jobs.get(job.key) === job) {
          const now = Date.now();
          job.attempts = (job.attempts || 0) + 1;
          if (!Number.isFinite(job.expiresAt)) job.expiresAt = now + lifetimeMs;
          job.nextAttemptAt = now + jobRetryDelay(job);
          if (expired(job, now)) {
            note(job, 'expired', 'Playlist requirement expired');
            finishJob(job);
          }
          dirty = true;
        }
      }
      if (dirty) await save();
    })().catch(() => warn('Playlist requirements unavailable')).finally(() => {
      running = null;
      if (rescan) {
        const nextDueOnly = !rescanAll;
        rescan = false;
        rescanAll = false;
        if (jobs.size) timer = setTimeout(() => void tick({dueOnly: nextDueOnly}), 0);
      } else if (jobs.size) {
        timer = setTimeout(() => void tick({dueOnly: true}), retryDelay());
      }
    });
    return running;
  }

  async function ensure(frame) {
    if (typeof frame.playlist !== 'string' || !frame.playlist || !frame.context?.client ||
        !Array.isArray(frame.items) || frame.items.some(item =>
          !Number.isSafeInteger(item.recordingId) || item.recordingId <= 0 ||
          typeof item.videoId !== 'string' || !item.videoId || !Array.isArray(item.videoIds) ||
          item.videoIds.some(video => typeof video !== 'string' || !video)))
      throw Error('Invalid playlist requirement');
    await load();
    const key = JSON.stringify([frame.context.user?.onBehalfOfUser || '', frame.playlist]);
    if (frame.exact === true) {
      // Exact reconciliation supersedes any in-flight pass for this playlist,
      // unless an identical exact requirement is already active.
      if (!frame.items.length) {
        jobs.delete(key);
        ledger.delete(key);
        reported.delete(frame.playlist);
      } else {
        const items = frame.items.map(item => ({
          ...structuredClone(item),
          videoIds: [...new Set([...item.videoIds, item.videoId])],
        }));
        const existing = jobs.get(key);
        if (existing?.exact === true &&
            JSON.stringify(existing.items) === JSON.stringify(items)) {
          existing.context = structuredClone(frame.context);
          existing.attempts = 0;
          existing.nextAttemptAt = 0;
          existing.expiresAt = Date.now() + lifetimeMs;
          delete existing.single;
        } else {
          jobs.set(key, {
            key, playlist: frame.playlist, context: structuredClone(frame.context), exact: true,
            attempts: 0, nextAttemptAt: 0, expiresAt: Date.now() + lifetimeMs, items,
          });
        }
      }
      await save();
      void tick({dueOnly: true});
      return;
    }
    let job = jobs.get(key);
    if (!job || job.exact) {
      job = {key, playlist: frame.playlist, context: structuredClone(frame.context),
        attempts: 0, nextAttemptAt: 0, expiresAt: Date.now() + lifetimeMs, items: []};
      jobs.set(key, job);
    } else {
      job.context = structuredClone(frame.context);
      job.attempts = 0;
      job.nextAttemptAt = 0;
      job.expiresAt = Date.now() + lifetimeMs;
      delete job.single;
    }
    const previous = job.items;
    job.items = [];
    for (const item of frame.items) {
      const existing = job.items.find(saved => saved.recordingId === item.recordingId) ||
        previous.find(saved => saved.recordingId === item.recordingId);
      if (existing) existing.videoIds = [...new Set([...existing.videoIds, ...item.videoIds, item.videoId])];
      const chosen = existing || {...structuredClone(item), videoIds: [...new Set([...item.videoIds, item.videoId])]};
      if (!job.items.includes(chosen)) job.items.push(chosen);
    }
    if (!job.items.length) {
      jobs.delete(key);
      ledger.delete(key);
      reported.delete(frame.playlist);
    }
    await save();
    void tick({dueOnly: true});
  }

  return {ensure, tick, hasPending};
}
