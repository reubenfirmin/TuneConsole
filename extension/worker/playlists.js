// Membership and exact sequence reconciliation belong to the browser. Nothing here
// replies to the app: provider responses only determine the extension's remaining work.
function createPlaylistRequirements({requests, origin, warn = () => {}, report = () => false,
    onReconciled = () => {}, onSettled = () => {},
    maxAttempts = 12, lifetimeMs = 3600000, baseRetryMs = 5000, maxRetryMs = 60000}) {
  const storageKey = 'playlist-requirements';
  const MAX_REPORTED = 256;
  const jobs = new Map();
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

  function finishJob(job) {
    jobs.delete(job.key);
    reported.delete(job.playlist);
  }

  function load() {
    return loaded ||= chrome.storage.local.get(storageKey).then(saved => {
      for (const job of saved[storageKey] || []) jobs.set(job.key, job);
    });
  }

  function save() {
    const snapshot = [...jobs.values()].map(job => structuredClone(job));
    // An earlier save must not overwrite a requirement received during a fetch.
    const result = saving.catch(() => {}).then(() => chrome.storage.local.set({[storageKey]: snapshot}));
    saving = result;
    return result;
  }

  async function request(job, endpoint, body, read = false) {
    const context = structuredClone(job.context);
    if (read) Object.assign(context.client, {clientName: 'WEB', clientVersion: '2.20260708.00.00'});
    const reply = await requests.handle({method: 'POST', timeoutMs: 15000, url: `${origin}/youtubei/v1/${endpoint}`,
      body: {...body, context}});
    if (reply.status !== 200) throw Error('Playlist request unavailable');
    const data = JSON.parse(reply.body);
    if (!data || data.error || data.responseContext?.mainAppWebResponseContext?.loggedOut === true)
      throw Error('Playlist response unavailable');
    return data;
  }

  function firstItems(data, playlist) {
    const tabs = data.contents?.twoColumnBrowseResultsRenderer?.tabs;
    const selected = tabs?.filter(tab => tab.tabRenderer?.selected === true || tabs.length === 1);
    if (selected?.length !== 1) throw Error('Playlist tab unavailable');
    const sections = selected[0].tabRenderer.content?.sectionListRenderer?.contents;
    // Music can return more than one section (for example a header or an
    // empty companion section). Rows come from every item section; the
    // playlist identity checks below still reject a wrong or incomplete read.
    if (!Array.isArray(sections) || !sections.length) {
      const content = selected[0].tabRenderer.content;
      throw Error(`Playlist section unavailable (content=${Object.keys(content || {}).join(',').slice(0, 60)})`);
    }
    const lists = sections.map(section => section.itemSectionRenderer?.contents).filter(Array.isArray);
    if (!lists.length) {
      throw Error(`Playlist rows unavailable (sections=${sections.length};` +
        `${sections.map(section => Object.keys(section)[0]).join(',').slice(0, 80)})`);
    }
    const rows = lists.flat();
    const shelves = rows.filter(row => row.playlistVideoListRenderer).map(row => row.playlistVideoListRenderer);
    if (shelves.length) {
      if (shelves.length !== 1 || shelves[0].playlistId !== playlist || shelves[0].continuations)
        throw Error('Playlist identity unavailable');
      return shelves[0].contents;
    }
    if (data.header?.playlistHeaderRenderer?.playlistId === playlist)
      return rows;
    if (rows.some(row => row.lockupViewModel))
      return rows;
    throw Error('Playlist identity unavailable');
  }

  function continuationItems(data) {
    const lists = ['onResponseReceivedActions', 'onResponseReceivedEndpoints'].flatMap(key =>
      (data[key] || []).filter(action => action.appendContinuationItemsAction)
        .map(action => action.appendContinuationItemsAction.continuationItems));
    if (lists.length !== 1) throw Error('Playlist continuation unavailable');
    return lists[0];
  }

  async function membership(job) {
    const rows = [], tokens = new Set();
    let body = {browseId: `VL${job.playlist}`, params: 'wgYCCAA='};
    for (let page = 0; page < 100; page++) {
      const data = await request(job, 'browse', body, true);
      const items = page ? continuationItems(data) : firstItems(data, job.playlist);
      if (!Array.isArray(items)) throw Error('Playlist rows unavailable');
      let next;
      for (const [index, row] of items.entries()) {
        const kinds = ['playlistVideoRenderer', 'lockupViewModel',
          'continuationItemRenderer', 'continuationItemViewModel'].filter(key => key in row);
        if (kinds.length !== 1) throw Error('Playlist row unavailable');
        if (row.continuationItemRenderer || row.continuationItemViewModel) {
          next = row.continuationItemRenderer?.continuationEndpoint?.continuationCommand?.token ||
            row.continuationItemViewModel?.continuationCommand?.innertubeCommand?.continuationCommand?.token;
          if (typeof next !== 'string' || !next || index !== items.length - 1 || tokens.has(next))
            throw Error('Playlist continuation unavailable');
          tokens.add(next);
        } else {
          const view = row.lockupViewModel;
          const renderer = row.playlistVideoRenderer;
          const video = renderer?.videoId || view?.contentId;
          if (typeof video !== 'string' || !video) throw Error('Playlist video unavailable');
          if (view) {
            const watch = view.rendererContext?.commandContext?.onTap?.innertubeCommand?.watchEndpoint;
            if (view.contentType !== 'LOCKUP_CONTENT_TYPE_VIDEO' || watch?.videoId !== video ||
                watch.playlistId !== job.playlist) throw Error('Playlist video identity unavailable');
          }
          const setVideoId = typeof renderer?.setVideoId === 'string' && renderer.setVideoId
            ? renderer.setVideoId : null;
          rows.push({videoId: video, setVideoId, editVideoId: video, matchIds: [video]});
        }
      }
      if (!next) return rows;
      body = {continuation: next};
    }
    throw Error('Playlist pagination unfinished');
  }

  function musicPageItems(data, page) {
    if (!page) {
      const sections = data.contents?.twoColumnBrowseResultsRenderer?.secondaryContents
        ?.sectionListRenderer?.contents;
      if (!Array.isArray(sections)) throw Error('Playlist music section unavailable');
      const shelves = sections.map(section => section?.musicPlaylistShelfRenderer).filter(Boolean);
      if (shelves.length !== 1) throw Error('Playlist music shelf unavailable');
      const shelf = shelves[0];
      if (shelf.continuations) throw Error('Playlist music continuation unavailable');
      if (!Array.isArray(shelf.contents)) return [];
      return shelf.contents;
    }
    const lists = ['onResponseReceivedActions', 'onResponseReceivedEndpoints'].flatMap(key =>
      (data[key] || []).filter(action => action.appendContinuationItemsAction)
        .map(action => action.appendContinuationItemsAction.continuationItems));
    if (lists.length === 1 && Array.isArray(lists[0])) return lists[0];
    const cont = data.continuationContents?.musicPlaylistShelfContinuation?.contents;
    if (Array.isArray(cont)) return cont;
    throw Error('Playlist music continuation unavailable');
  }

  function musicRowIdentity(raw) {
    const playlistVideo = raw.playlistItemData?.videoId || '';
    const watchVideo = raw.overlay?.musicItemThumbnailOverlayRenderer?.content?.musicPlayButtonRenderer
      ?.playNavigationEndpoint?.watchEndpoint?.videoId || '';
    const titleWatch = raw.flexColumns?.[0]?.musicResponsiveListItemFlexColumnRenderer?.text?.runs?.[0]
      ?.navigationEndpoint?.watchEndpoint?.videoId || '';
    const videoId = playlistVideo || watchVideo || titleWatch;
    if (!videoId) throw Error('Playlist music video unavailable');
    const setVideoId = typeof raw.playlistItemData?.playlistSetVideoId === 'string' &&
      raw.playlistItemData.playlistSetVideoId ? raw.playlistItemData.playlistSetVideoId : null;
    const matchIds = new Set([videoId]);
    if (watchVideo) matchIds.add(watchVideo);
    if (titleWatch) matchIds.add(titleWatch);
    let editVideoId = watchVideo || videoId;
    const menu = raw.menu?.menuRenderer;
    for (const button of menu?.topLevelButtons || []) {
      const target = button?.likeButtonRenderer?.target?.videoId;
      if (typeof target === 'string' && target) matchIds.add(target);
    }
    for (const item of menu?.items || []) {
      const actions = item?.menuServiceItemRenderer?.serviceEndpoint?.playlistEditEndpoint?.actions || [];
      for (const action of actions) {
        if (action?.action === 'ACTION_REMOVE_VIDEO' && setVideoId && action.setVideoId === setVideoId &&
            typeof action.removedVideoId === 'string' && action.removedVideoId) {
          editVideoId = action.removedVideoId;
          matchIds.add(action.removedVideoId);
        }
      }
    }
    return {videoId, setVideoId, editVideoId, matchIds: [...matchIds]};
  }

  async function musicRows(job) {
    const rows = [], tokens = new Set();
    let body = {browseId: `VL${job.playlist}`};
    for (let page = 0; page < 100; page++) {
      const data = await request(job, 'browse', body, false);
      const items = musicPageItems(data, page);
      let next;
      for (const [index, row] of items.entries()) {
        if (row.continuationItemRenderer) {
          next = row.continuationItemRenderer.continuationEndpoint?.continuationCommand?.token;
          if (typeof next !== 'string' || !next || index !== items.length - 1 || tokens.has(next))
            throw Error('Playlist music continuation unavailable');
          tokens.add(next);
        } else if (row.musicResponsiveListItemRenderer) {
          rows.push(musicRowIdentity(row.musicResponsiveListItemRenderer));
        } else if (!(page === 0 && items.length === 1 && row.messageRenderer)) {
          throw Error('Playlist music row unavailable');
        }
      }
      if (!next) return rows;
      body = {continuation: next};
    }
    throw Error('Playlist music pagination unfinished');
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

  async function exactRows(job) {
    try {
      return await musicRows(job);
    } catch (musicError) {
      if (jobs.get(job.key) !== job) throw musicError;
      try { return await membership(job); }
      catch (webError) { throw webError || musicError; }
    }
  }

  async function applyExact(job) {
    let rows;
    try { rows = await exactRows(job); }
    catch (error) { note(job, 'membership-read', error); throw error; }
    if (jobs.get(job.key) !== job) return;
    let {matched, extras, missing} = matchExact(rows, job.items);
    let mutated = false;

    if (extras.length) {
      if (extras.some(row => !row.setVideoId)) {
        try { rows = await musicRows(job); }
        catch (error) { note(job, 'handle-read', error); throw error; }
        if (jobs.get(job.key) !== job) return;
        ({matched, extras, missing} = matchExact(rows, job.items));
      }
      if (extras.some(row => !row.setVideoId)) {
        note(job, 'remove-handles', 'Playlist handles unavailable');
        throw Error('Playlist handles unavailable');
      }
      const removedHandles = new Set();
      for (let start = 0; start < extras.length; start += 100) {
        if (jobs.get(job.key) !== job) return;
        const batch = extras.slice(start, start + 100);
        const result = await request(job, 'browse/edit_playlist', {
          playlistId: job.playlist,
          actions: batch.map(row => ({
            action: 'ACTION_REMOVE_VIDEO', setVideoId: row.setVideoId,
            removedVideoId: row.editVideoId || row.videoId,
          })),
        });
        if (jobs.get(job.key) !== job) return;
        if (result.status !== 'STATUS_SUCCEEDED') {
          note(job, 'remove-rejected', result.status);
          throw Error(`Playlist remove rejected: ${result.status}`);
        }
        mutated = true;
        for (const row of batch) removedHandles.add(row.setVideoId);
      }
      rows = rows.filter(row => !removedHandles.has(row.setVideoId));
      ({matched, extras, missing} = matchExact(rows, job.items));
    }

    if (missing.length) {
      // Never send DEDUPE_OPTION_SKIP: only add recordings not already present
      // in the playlist (deliberate repeated occurrences stay with mirror recovery).
      const presentNow = new Set(rows.flatMap(row => row.matchIds));
      const addable = [];
      const seenAdd = new Set();
      for (const item of missing) {
        if (item.videoIds.some(video => presentNow.has(video)) || seenAdd.has(item.recordingId)) continue;
        seenAdd.add(item.recordingId);
        addable.push(item);
      }
      let incomplete = false;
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
                  } else {
                    note(job, 'add-rejected', singleResult.status);
                    incomplete = true;
                  }
                } catch (error) {
                  note(job, 'add-failed', error);
                  warn('Playlist membership remains pending');
                  incomplete = true;
                }
              }
            } else {
              incomplete = true;
            }
            continue;
          }
          mutated = true;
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
      const prefixOrdered = addable.length > 0 && rows.length + addable.length === job.items.length &&
        rows.every((row, index) => row.matchIds.some(video => job.items[index].videoIds.includes(video))) &&
        addable.every((item, offset) => item === job.items[rows.length + offset]);
      if (prefixOrdered) {
        if (jobs.get(job.key) === job) finishJob(job);
        await save();
        if (mutated) onReconciled(job.playlist);
        else onSettled(job.playlist);
        return;
      }
      if (addable.length) {
        try { rows = await exactRows(job); }
        catch (error) {
          if (mutated) onReconciled(job.playlist);
          note(job, 'membership-read', error);
          throw error;
        }
        if (jobs.get(job.key) !== job) return;
        ({matched, extras, missing} = matchExact(rows, job.items));
      }
      if (extras.length || missing.some(item => !item.videoIds.some(v => rows.some(r => r.matchIds.includes(v))))) {
        await save();
        if (mutated) onReconciled(job.playlist);
        return;
      }
    }

    const ordered = !missing.length && matched.length === rows.length && matched.every((idx, i) => idx === i);
    if (!missing.length && !ordered) {
      if (rows.some(row => !row.setVideoId)) {
        try { rows = await musicRows(job); }
        catch (error) {
          if (mutated) onReconciled(job.playlist);
          note(job, 'handle-read', error);
          throw error;
        }
        if (jobs.get(job.key) !== job) return;
        ({matched, extras, missing} = matchExact(rows, job.items));
      }
      if (extras.length || missing.length || rows.some(row => !row.setVideoId)) {
        if (mutated) onReconciled(job.playlist);
        throw Error('Playlist handles unavailable');
      }
      const current = rows.map(row => row.setVideoId);
      const target = matched.map(idx => rows[idx].setVideoId);
      for (let i = target.length - 2; i >= 0; i--) {
        const curIdx = current.indexOf(target[i]);
        const succIdx = current.indexOf(target[i + 1]);
        if (curIdx === succIdx - 1) continue;
        if (jobs.get(job.key) !== job) return;
        const result = await request(job, 'browse/edit_playlist', {
          playlistId: job.playlist,
          actions: [{
            action: 'ACTION_MOVE_VIDEO_BEFORE',
            setVideoId: target[i],
            movedSetVideoIdSuccessor: target[i + 1],
          }],
        });
        if (jobs.get(job.key) !== job) return;
        if (result.status !== 'STATUS_SUCCEEDED') {
          note(job, 'move-rejected', result.status);
          if (mutated) onReconciled(job.playlist);
          throw Error(`Playlist move rejected: ${result.status}`);
        }
        mutated = true;
        current.splice(curIdx, 1);
        current.splice(current.indexOf(target[i + 1]), 0, target[i]);
      }
    }

    if (jobs.get(job.key) === job) finishJob(job);
    await save();
    if (mutated) onReconciled(job.playlist);
    else onSettled(job.playlist);
  }

  async function apply(job) {
    if (job.exact === true) return applyExact(job);
    let rows;
    try { rows = await membership(job); }
    catch (error) { note(job, 'membership-read', error); throw error; }
    if (jobs.get(job.key) !== job) return;
    const present = new Set(rows.map(row => row.videoId));
    // A local file and every known YouTube source still name the same recording.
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
                  job.items = job.items.filter(current => current.recordingId !== item.recordingId);
                  await save();
                } else {
                  note(job, 'add-rejected', singleResult.status);
                }
              } catch (error) {
                note(job, 'add-failed', error);
                warn('Playlist membership remains pending');
              }
            }
          }
          continue;
        }
        mutated = true;
        const done = new Set(batch.map(item => item.recordingId));
        job.items = job.items.filter(item => !done.has(item.recordingId));
        await save();
      } catch (error) {
        // A lost reply retains the requirement. A later pass checks membership
        // again and uses the same duplicate-rejecting add if still necessary.
        note(job, 'add-failed', error);
        warn('Playlist membership remains pending');
      }
    }
    if (jobs.get(job.key) === job && !job.items.length) finishJob(job);
    await save();
    if (mutated) onReconciled(job.playlist);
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
      reported.delete(frame.playlist);
    }
    await save();
    void tick({dueOnly: true});
  }

  return {ensure, tick, hasPending};
}
