// Positive membership requirements belong to the browser. Nothing here replies to
// the app: provider responses only determine the extension's remaining work.
function createPlaylistRequirements({requests, origin, warn = () => {}, report = () => false}) {
  const storageKey = 'playlist-requirements';
  const jobs = new Map();
  let loaded, running, timer, saving = Promise.resolve();
  const reported = new Map();
  // Log-only diagnostic for the application log. The app never reads it to
  // decide, retry, complete or acknowledge anything.
  function note(job, stage, error) {
    const message = String(error?.message || error || '').slice(0, 200);
    const key = `${stage}:${message}`;
    if (reported.get(job.playlist) === key) return;
    reported.set(job.playlist, key);
    report({type: 'queue-report', area: 'playlist-requirements', playlist: String(job.playlist).slice(0, 64),
      stage, error: message, pending: job.items.length});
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
    if (data.header?.playlistHeaderRenderer?.playlistId !== playlist)
      throw Error('Playlist identity unavailable');
    return rows;
  }

  function continuationItems(data) {
    const lists = ['onResponseReceivedActions', 'onResponseReceivedEndpoints'].flatMap(key =>
      (data[key] || []).filter(action => action.appendContinuationItemsAction)
        .map(action => action.appendContinuationItemsAction.continuationItems));
    if (lists.length !== 1) throw Error('Playlist continuation unavailable');
    return lists[0];
  }

  async function membership(job) {
    const videos = new Set(), tokens = new Set();
    let body = {browseId: `VL${job.playlist}`, params: 'wgYCCAA='};
    for (let page = 0; page < 100; page++) {
      const data = await request(job, 'browse', body, true);
      const rows = page ? continuationItems(data) : firstItems(data, job.playlist);
      if (!Array.isArray(rows)) throw Error('Playlist rows unavailable');
      let next;
      for (const [index, row] of rows.entries()) {
        const kinds = ['playlistVideoRenderer', 'lockupViewModel',
          'continuationItemRenderer', 'continuationItemViewModel'].filter(key => key in row);
        if (kinds.length !== 1) throw Error('Playlist row unavailable');
        if (row.continuationItemRenderer || row.continuationItemViewModel) {
          next = row.continuationItemRenderer?.continuationEndpoint?.continuationCommand?.token ||
            row.continuationItemViewModel?.continuationCommand?.innertubeCommand?.continuationCommand?.token;
          if (typeof next !== 'string' || !next || index !== rows.length - 1 || tokens.has(next))
            throw Error('Playlist continuation unavailable');
          tokens.add(next);
        } else {
          const view = row.lockupViewModel;
          const video = row.playlistVideoRenderer?.videoId || view?.contentId;
          if (typeof video !== 'string' || !video) throw Error('Playlist video unavailable');
          if (view) {
            const watch = view.rendererContext?.commandContext?.onTap?.innertubeCommand?.watchEndpoint;
            if (view.contentType !== 'LOCKUP_CONTENT_TYPE_VIDEO' || watch?.videoId !== video ||
                watch.playlistId !== job.playlist) throw Error('Playlist video identity unavailable');
          }
          videos.add(video);
        }
      }
      if (!next) return videos;
      body = {continuation: next};
    }
    throw Error('Playlist pagination unfinished');
  }

  async function apply(job) {
    let present;
    try { present = await membership(job); }
    catch (error) { note(job, 'membership-read', error); throw error; }
    if (jobs.get(job.key) !== job) return;
    // A local file and every known YouTube source still name the same recording.
    job.items = job.items.filter(item => !item.videoIds.some(video => present.has(video)));
    await save();
    const pending = [...job.items];
    const size = job.single ? 1 : 100;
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
          continue;
        }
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
    if (jobs.get(job.key) === job && !job.items.length) jobs.delete(job.key);
    await save();
  }

  function tick() {
    if (running) return running;
    clearTimeout(timer);
    running = (async () => {
      await load();
      for (const job of [...jobs.values()]) {
        try { await apply(job); }
        catch (_) { warn('Playlist membership remains pending'); }
      }
    })().catch(() => warn('Playlist requirements unavailable')).finally(() => {
      running = null;
      if (jobs.size) timer = setTimeout(tick, 5000);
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
    let job = jobs.get(key);
    if (!job) {
      job = {key, playlist: frame.playlist, context: structuredClone(frame.context), items: []};
      jobs.set(key, job);
    } else {
      job.context = structuredClone(frame.context);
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
    if (!job.items.length) jobs.delete(key);
    await save();
    void tick();
  }

  return {ensure, tick};
}
