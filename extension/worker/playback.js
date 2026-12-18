// Owns playback selection, pending observations, the ordered relay, and one rescue episode.
// All tab creation/navigation uses musicTabs.coordinate(); controls never create tabs.
function createPlayback({origin, appOrigin, musicTabs, sensors, send, warn, radioSession = null}) {
  const playingTabs = new Set(), mediaMutedTabs = new Set(), pendingPlays = new Map();
  const pausedObservations = new Map();
  const listeningOutput = new Map();
  let observation = 0;
  let playbackTabId = null, rescue = null, relay = Promise.resolve();
  let requestedPlayback = null;
  let contextLoad, contextWrites = Promise.resolve();
  const navigation = createRetainedIntent({key: 'navigation-intent', apply: applyNavigation, warn});
  const controls = createRetainedIntent({key: 'playback-intent', apply: applyControl, warn});
  const seeking = createRetainedIntent({key: 'seek-intent', apply: applyControl, warn});
  const skipping = createRetainedIntent({key: 'next-intent', apply: applyNext, warn});
  const RESCUE_WAIT_MS = 2500, RESCUE_DWELL_MS = 600, RESCUE_RETRY_MS = 500, RESCUE_TIMEOUT_MS = 6000;

  function loadContext() {
    return contextLoad ||= (async () => {
      try { requestedPlayback = (await chrome.storage?.local?.get('playback-context'))?.['playback-context'] || null; }
      catch (error) { warn('Playback context restore failed', error); }
    })();
  }

  function saveContext() {
    const snapshot = requestedPlayback ? {...requestedPlayback} : null;
    contextWrites = contextWrites.catch(() => {}).then(() => chrome.storage?.local?.set({'playback-context': snapshot}));
    void contextWrites.catch(error => warn('Playback context save failed', error));
  }

  async function tick() {
    await loadContext();
    return Promise.all([navigation.tick(), controls.tick(), seeking.tick(), skipping.tick()]);
  }

  async function pickTab() {
    const tabs = await musicTabs.list();
    if (!tabs.length) return null;
    const unmuted = tabs.filter(t => !t.mutedInfo?.muted && !mediaMutedTabs.has(t.id));
    const playing = unmuted.find(t => t.audible) ||
      unmuted.find(t => t.id === playbackTabId && playingTabs.has(t.id)) ||
      unmuted.find(t => playingTabs.has(t.id)) ||
      unmuted.find(t => t.id === playbackTabId) || tabs.find(t => t.id === playbackTabId);
    return playing || tabs.find(t => t.active) ||
      tabs.slice().sort((a, b) => (b.lastAccessed || 0) - (a.lastAccessed || 0))[0];
  }

  function cancelRescue() {
    if (!rescue) return;
    clearTimeout(rescue.timer);
    clearTimeout(rescue.retryTimer);
    rescue = null;
  }

  function matchesRescue(episode, state, documentUrl) {
    const playlist = value => (value || '').replace(/^RDAMPL/, '');
    if (episode.playbackId && state.playbackId !== episode.playbackId) return false;
    let videoMatches = !episode.videoId || state.videoId === episode.videoId;
    // A request token alone can be reported while the old player is audible.
    // Accept another video only when the token-bearing page and player agree.
    if (!videoMatches && episode.playbackId && state.videoId && documentUrl) {
      const page = new URL(documentUrl);
      videoMatches = page.origin === origin && page.searchParams.get('tcPlayback') === episode.playbackId &&
        page.searchParams.get('v') === state.videoId;
    }
    return videoMatches &&
      (!episode.playlist || playlist(state.playlist) === playlist(episode.playlist));
  }

  function prepareRescue(tabId, url, launchId, allowForeground) {
    cancelRescue();
    playingTabs.delete(tabId);
    mediaMutedTabs.delete(tabId);
    pendingPlays.delete(tabId);
    const target = new URL(url);
    return rescue = {tabId, launchId, url: target.href, requestedAt: Date.now(), videoId: target.searchParams.get('v') || '',
      playlist: target.searchParams.get('list') || '', playbackId: target.searchParams.get('tcPlayback'),
      allowForeground, foregrounded: false};
  }

  function reportRecovery(episode, action) {
    const {launchId} = episode;
    if (typeof launchId !== 'string' || !launchId || launchId.length > 64) return;
    send({type: 'radio-launch-recovery', launchId, action, extensionVersion: chrome.runtime.getManifest?.()?.version});
  }

  function armRescue(episode, previousUrl = null) {
    if (rescue !== episode) return;
    episode.previousUrl = previousUrl;
    episode.timer = setTimeout(() => runRescue(episode), RESCUE_WAIT_MS);
    // A document-bound request can safely resume its own player as soon as
    // the receiver loads. Keep the foreground fallback on its existing delay.
    if (episode.playbackId) attemptRescue(episode);
  }

  function confirmRescue(episode) {
    if (rescue !== episode || episode.confirmed) return;
    playingTabs.add(episode.tabId);
    if (!episode.foregrounded) { cancelRescue(); return; }
    // Native output and heartbeats settle the nudge even if its ensure-playing
    // reply is delayed. Stream planning must never hold the YouTube tab open.
    episode.confirmed = true;
    clearTimeout(episode.retryTimer);
    clearTimeout(episode.timer);
    const remaining = Math.max(0, RESCUE_DWELL_MS - (Date.now() - episode.startedAt));
    episode.timer = setTimeout(() => finishRescue(episode), remaining);
  }

  async function runRescue(episode) {
    if (rescue !== episode || episode.foregrounded) return;
    if (episode.allowForeground) await foregroundRescue(episode);
    else if (episode.confirming) await episode.confirming;
    if (rescue !== episode || episode.confirmed) return;
    episode.startedAt ??= Date.now();
    episode.timer = setTimeout(() => {
      warn("Playback nudge timed out", episode.tabId);
      return finishRescue(episode);
    }, RESCUE_TIMEOUT_MS);
    attemptRescue(episode);
  }

  async function foregroundRescue(episode) {
    const {tabId} = episode;
    let returnTab = null;
    try {
      const [current] = await chrome.tabs.query({active: true, lastFocusedWindow: true});
      if (current && current.id !== tabId) returnTab = current;
    } catch (e) {}
    if (rescue !== episode) return;
    episode.returnTab = returnTab;
    episode.startedAt = Date.now();
    try {
      if (episode.previousUrl && episode.previousUrl !== episode.url) {
        const tab = await chrome.tabs.get(tabId);
        if (rescue !== episode) return;
        if (tab.url === episode.previousUrl && !tab.pendingUrl) {
          await musicTabs.suppressBeforeUnload(tabId);
          const current = await chrome.tabs.get(tabId);
          if (episode.confirming) await episode.confirming;
          if (rescue !== episode) return;
          if (current.url === episode.previousUrl && !current.pendingUrl) {
            episode.foregrounded = true;
            reportRecovery(episode, 'navigate');
            await chrome.tabs.update(tabId, {url: episode.url});
          }
        }
      }
      if (episode.confirming) await episode.confirming;
      if (rescue !== episode) return;
      episode.foregrounded = true;
      reportRecovery(episode, 'activate');
      const shown = await chrome.tabs.update(tabId, {active: true});
      if (rescue !== episode) return;
      if (returnTab && shown.windowId != null && shown.windowId !== returnTab.windowId) {
        await chrome.windows.update(shown.windowId, {focused: true});
      }
    } catch (e) {
      if (rescue === episode) cancelRescue();
      return;
    }
  }

  async function attemptRescue(episode) {
    if (rescue !== episode || episode.finishing || episode.confirmed) return;
    clearTimeout(episode.retryTimer);
    episode.retryTimer = setTimeout(() => attemptRescue(episode), RESCUE_RETRY_MS);
    if (episode.inFlight) return;
    episode.inFlight = true;
    try {
      const reply = await chrome.tabs.sendMessage(episode.tabId, {type: "ensure-playing",
        url: episode.url, videoId: episode.videoId, playlist: episode.playlist,
        ...(episode.playbackId ? {playbackId: episode.playbackId} : {})});
      if (rescue !== episode || episode.finishing || !reply?.playing) return;
      const tab = await chrome.tabs.get(episode.tabId);
      if (rescue !== episode || episode.finishing || !matchesRescue(episode, reply, tab?.url)) return;
      confirmRescue(episode);
    } catch (e) {
      if (rescue === episode && !episode.finishing) await sensors.inject(episode.tabId);
    } finally { episode.inFlight = false; }
  }

  async function finishRescue(episode) {
    if (rescue !== episode || episode.finishing) return;
    episode.finishing = true;
    clearTimeout(episode.timer);
    clearTimeout(episode.retryTimer);
    const {tabId, returnTab} = episode;
    try {
      const fromApp = returnTab && (returnTab.url || "").startsWith(appOrigin + "/");
      if (!returnTab || (!fromApp && !playingTabs.has(tabId))) return;
      const [current] = await chrome.tabs.query({active: true, lastFocusedWindow: true});
      if (rescue !== episode || !current || current.id !== tabId) return;
      await chrome.tabs.update(returnTab.id, {active: true});
      if (rescue === episode && returnTab.windowId != null && returnTab.windowId !== current.windowId) {
        await chrome.windows.update(returnTab.windowId, {focused: true});
      }
    } catch (e) {}
    finally { if (rescue === episode) cancelRescue(); }
  }

  async function driveTab(tabId, type) {
    try {
      await sendWithInject({tabId, send: () => chrome.tabs.sendMessage(tabId, {type}),
        inject: id => sensors.inject(id), onlyMissing: false});
    } catch (e) {}
  }

  async function pauseOthers(keepId) {
    const tabs = await musicTabs.list();
    await Promise.all(tabs.filter(t => t.id !== keepId).map(async tab => {
      await driveTab(tab.id, "pause");
      playingTabs.delete(tab.id);
    }));
  }

  async function stageNavigate(url, launchId, continuation = false, generated = false, playbackId = null,
      playlistContext = null, albumContext = null) {
    // A new selection supersedes controls for the preceding occurrence. Persist
    // before attempting browser work so suspension cannot silently drop it.
    await loadContext();
    await Promise.all([controls.cancel(), seeking.cancel(), skipping.cancel()]);
    await navigation.stage({url, launchId, continuation, generated, playbackId,
      playlistContext, albumContext});
    return () => navigation.tick();
  }

  async function navigate(url, launchId, continuation = false, generated = false, playbackId = null,
      playlistContext = null, albumContext = null) {
    const run = await stageNavigate(url, launchId, continuation, generated, playbackId,
      playlistContext, albumContext);
    return run();
  }

  async function applyNavigation({url, launchId, continuation, generated, playbackId,
      playlistContext, albumContext}, {current, checkpoint, state}) {
    let target;
    try { target = new URL(url); if (target.origin !== origin) return {ok: false, done: true}; }
    catch (e) { return {ok: false, done: true}; }
    if (playbackId) {
      // A distinct document keeps the occurrence ID with its media events, even
      // when the next command navigates the same tab to the exact same video.
      target.searchParams.set('tcPlayback', playbackId);
      url = target.href;
    }
    const receivedAt = Date.now();
    return musicTabs.coordinate(async () => {
      const admittedAt = Date.now();
      const tab = await pickTab();
      if (!current()) return {ok: false};
      const selectedAt = Date.now();
      const context = playbackId && typeof playlistContext === 'string' ? playlistContext : null;
      const album = playbackId && Number.isSafeInteger(albumContext) && albumContext > 0 ? albumContext : null;
      const requestedVideo = (generated || context || album) && target.searchParams.get('v');
      const requestedTrack = (tabId, departingDocument = null) => requestedVideo ? {
        tabId, videoId: requestedVideo, playbackId, generated, playlistContext: context, albumContext: album,
        playlist: target.searchParams.get('list') || '',
        departingDocument, documentId: null, deadline: Date.now() + 30000,
      } : null;
      const alreadyNavigated = tab && ((state.dispatched || playbackId) && (tab.pendingUrl || tab.url) === url ||
        playbackId && requestedPlayback?.tabId === tab.id && requestedPlayback.playbackId === playbackId &&
        requestedPlayback.documentId);
      if (alreadyNavigated) {
        // A lost tabs.update reply must not reload an already-started document.
        // Its immutable token and independent observations establish ownership.
        playbackTabId = tab.id;
        requestedPlayback ||= requestedTrack(tab.id);
        saveContext();
        armRescue(prepareRescue(tab.id, url, launchId, !continuation));
        return {ok: true, done: true};
      }
      requestedPlayback = null;
      saveContext();
      const allowForeground = !continuation;
      const report = (method, dispatchedAt = null) => {
        if (typeof launchId !== 'string' || !launchId || launchId.length > 64) return;
        send({type: 'radio-launch-timing', launchId, method, receivedAt, admittedAt, selectedAt, dispatchedAt});
      };
      if (tab) {
        const episode = prepareRescue(tab.id, url, launchId, allowForeground);
        try {
          // Token-bearing launches require a new document. A SPA route change
          // cannot replace the content sensor's immutable navigation token.
          const fromPage = !playbackId && launchId && await musicTabs.navigateLoaded(tab, url);
          if (!current()) return {ok: false};
          if (fromPage) { requestedPlayback = requestedTrack(tab.id); saveContext(); }
          if (!fromPage) {
            const documentId = await musicTabs.suppressBeforeUnload(tab.id);
            if (!current()) return {ok: false};
            if (continuation) episode.departingDocument = documentId;
            requestedPlayback = requestedTrack(tab.id, documentId);
            saveContext();
            if (!(await checkpoint({tabId: tab.id, dispatched: true}))) return {ok: false};
            await chrome.tabs.update(tab.id, {url});
          }
          if (!current()) return {ok: false};
          playbackTabId = tab.id;
          armRescue(episode, fromPage ? tab.url : null);
          report(fromPage ? 'loaded-tab' : 'tab-update', Date.now());
          await pauseOthers(tab.id);
          return {ok: true, done: true};
        } catch (e) {
          if (current()) { requestedPlayback = null; saveContext(); }
          if (rescue === episode) cancelRescue();
          report('failed');
          warn("Navigate update failed", e);
          return {ok: false};
        }
      } else {
        try {
          const made = await chrome.tabs.create({url, active: false});
          if (!current()) return {ok: false};
          if (made && made.id != null) {
            playbackTabId = made.id;
            requestedPlayback = requestedTrack(made.id);
            saveContext();
            armRescue(prepareRescue(made.id, url, launchId, allowForeground));
            report('new-tab', Date.now());
            await pauseOthers(made.id);
            return {ok: true, done: true};
          }
        } catch (e) { report('failed'); }
        return {ok: false};
      }
    }).catch(e => warn("Navigate failed", e));
  }

  async function stageNext(videoId, brandId, ratingAdvance, playlist, queueIndex, desired = null) {
    const message = {type: "next", videoId};
    if (brandId !== undefined) message.brandId = brandId;
    if (ratingAdvance === true) message.ratingAdvance = true;
    if (playlist !== undefined) message.playlist = playlist;
    if (queueIndex !== undefined) message.queueIndex = queueIndex;
    if (desired?.targetVideoId && desired?.targetPlaylist) {
      message.targetVideoId = desired.targetVideoId;
      message.targetPlaylist = desired.targetPlaylist;
      if (Number.isSafeInteger(desired.targetIndex)) message.targetIndex = desired.targetIndex;
      if (Array.isArray(desired.videoIds)) message.videoIds = desired.videoIds;
      if (Array.isArray(desired.videoIdGroups)) message.videoIdGroups = desired.videoIdGroups;
    }
    // One ID names one navigation, including retries after worker restart.
    message.intentId = `${Date.now()}-${Math.random().toString(36).slice(2)}`;
    await seeking.cancel();
    await skipping.stage(message);
    return () => skipping.tick();
  }

  async function next(videoId, brandId, ratingAdvance, playlist, queueIndex, desired = null) {
    const run = await stageNext(videoId, brandId, ratingAdvance, playlist, queueIndex, desired);
    return run();
  }

  async function applyNext(message, {current, checkpoint, state}) {
    const {videoId, brandId} = message;
    if (!videoId) return {ok: false, done: true, error: "Displayed song is missing"};
    const tab = await pickTab();
    if (!current()) return {ok: false};
    if (!tab) return {ok: false, error: "No music player is available"};
    if (state.tabId != null && state.tabId !== tab.id) return {ok: false, done: true};
    if (brandId !== undefined && typeof brandId !== "string")
      return {ok: false, done: true, error: "Invalid player account"};
    const ready = result => result.ok && result.reply?.receiverRevision >= TC_CONFIG.receiverRevision &&
      result.reply.mainRevision >= TC_CONFIG.sensorRevision &&
      typeof result.reply.documentToken === 'string';
    const checked = await ensureReadySensor({tabId: tab.id, probe: () => sensors.ping(tab.id, false),
      ready, inject: id => sensors.inject(id), current});
    if (checked.aborted) return {ok: false};
    const sensor = checked.result;
    if (!ready(sensor)) return {ok: false, error: "The player needs updated intent controls"};
    // A fresh document cannot know whether the old document already navigated.
    // Retire that ambiguous advance rather than applying it to a new player.
    const documentToken = sensor.reply.documentToken;
    if (state.documentToken && state.documentToken !== documentToken) return {ok: false, done: true};
    if (!(await checkpoint({tabId: tab.id, documentToken}))) return {ok: false};
    try {
      const result = await sendWithInject({
        tabId: tab.id, send: () => chrome.tabs.sendMessage(tab.id, message),
        inject: id => sensors.inject(id), shouldRetry: current,
      });
      if (result?.aborted) return {ok: false};
      return {...result, ok: !!result?.ok, done: result?.ok === true || result?.stale === true || result?.attempted === true};
    } catch (error) { return {ok: false, error: String(error)}; }
  }

  async function stagePlayPause(frame = {}) {
    if (!['play', 'pause', 'seek'].includes(frame.action)) return () => ({ok: false});
    if (frame.action === 'pause') {
      // A delayed Next navigates Music and starts audio. Retire it before
      // delivering Pause so neither its timer nor a worker restart can play it.
      await Promise.all([navigation.cancel(), skipping.cancel()]);
      cancelRescue();
    }
    const slot = frame.action === 'seek' ? seeking : controls;
    await slot.stage({...frame,
      ...(frame.action === 'seek' ? {intentId: `${Date.now()}-${Math.random().toString(36).slice(2)}`} : {})});
    return () => slot.tick();
  }

  async function playPause(frame = {}) {
    const run = await stagePlayPause(frame);
    return run();
  }

  async function applyControl(frame, {current, checkpoint, state}) {
    const confirmedPlay = frame.action === "play";
    // Resume the tab that published the displayed player, even if another tab gained focus.
    const tab = state.tabId != null || frame.resumeOnly || confirmedPlay || frame.action === 'seek' ?
      (await musicTabs.list()).find(t => t.id === (state.tabId ?? playbackTabId)) : await pickTab();
    if (!current()) return {ok: false};
    if (!tab) {
      if (frame.resumeOnly) send({type: "player-closed"});
      return {ok: false, error: "No music player is available"};
    }
    if (!(await checkpoint({tabId: tab.id}))) return {ok: false};
    // A manual pause must win over startup recovery, including an in-flight nudge.
    if (frame.action !== "play" && rescue?.tabId === tab.id &&
        (!frame.videoId || !rescue.videoId || frame.videoId === rescue.videoId)) cancelRescue();
    {
      const minimum = TC_CONFIG.receiverRevision;
      const ready = ({reply}) => reply?.receiverRevision >= minimum &&
        (!confirmedPlay || reply.mainRevision >= TC_CONFIG.sensorRevision);
      const checked = await ensureReadySensor({
        tabId: tab.id, probe: () => sensors.ping(tab.id, confirmedPlay),
        ready, inject: id => sensors.inject(id), current,
      });
      if (checked.aborted) return {ok: false};
      const receiver = checked.result;
      if (!ready(receiver))
        return {ok: false, error: "Reload YouTube Music to update its TuneConsole controls"};
      if (frame.action === 'seek') {
        const documentToken = receiver.reply.documentToken;
        if (typeof documentToken !== 'string') return {ok: false};
        if (state.documentToken && state.documentToken !== documentToken) return {ok: false, done: true};
        if (!(await checkpoint({documentToken}))) return {ok: false};
      }
    }
    const message = {type: 'player-control', action: frame.action};
    // Confirmation here is private to extension retry ownership. The app never
    // waits for it; MAIN still validates the exact target before changing audio.
    message.confirm = true;
    if (frame.videoId) message.videoId = frame.videoId;
    if (frame.brandId !== undefined) message.brandId = frame.brandId;
    if (frame.playlist !== undefined) message.playlist = frame.playlist;
    if (Number.isSafeInteger(frame.queueIndex)) message.queueIndex = frame.queueIndex;
    if (frame.action === 'seek') message.position = frame.position;
    if (frame.intentId) message.intentId = frame.intentId;
    if (frame.resumeOnly) Object.assign(message, {resumeOnly: true, videoId: frame.videoId});
    const deliver = async () => await chrome.tabs.sendMessage(tab.id, message) ||
      {ok: false, error: "Playback was not confirmed. Check YouTube Music before trying again."};
    let retried = false;
    try {
      const result = await sendWithInject({
        tabId: tab.id, send: deliver, inject: id => sensors.inject(id),
        shouldRetry: current, onMissing: () => { retried = true; },
      });
      if (result?.aborted) return {ok: false};
      return {...result, done: result?.ok === true || result?.stale === true || result?.attempted === true};
    } catch (error) {
      return {ok: false, error: retried ? "The YouTube Music player is unavailable"
        : "Playback was not confirmed. Check YouTube Music before trying again."};
    }
  }

  async function refreshView(playlist) {
    for (const tab of await musicTabs.list()) {
      try {
        await sendWithInject({tabId: tab.id, send: () => chrome.tabs.sendMessage(tab.id, {type: "refresh-view", playlist}),
          inject: id => sensors.inject(id), onlyMissing: false});
      } catch (e) {}
    }
  }

  async function pauseForTv() {
    // Cancel a pending playback rescue before it can resume audio behind TV.
    cancelRescue();
    // Local output is the coordinated exception. No retained browser command
    // may resume audio after this confirmed all-tab pause.
    await Promise.all([navigation.cancel(), controls.cancel(), seeking.cancel(), skipping.cancel()]);
    await loadContext();
    requestedPlayback = null;
    saveContext();
    return musicTabs.coordinate(async () => {
      for (const tab of await musicTabs.list()) {
        if (radioSession) await radioSession.cancelTab(tab.id);
        const {result: receiver} = await ensureReadySensor({
          tabId: tab.id, probe: () => sensors.ping(tab.id, false),
          ready: r => r.reply?.receiverRevision >= 11, inject: id => sensors.inject(id),
        });
        if (!(receiver.reply?.receiverRevision >= 11))
          return {ok: false, error: 'Reload the TuneConsole browser extension'};
        const reply = await chrome.tabs.sendMessage(tab.id, {type: 'pause-for-tv'});
        if (!reply?.ok || reply.paused !== true) return {ok: false, error: 'Audio pause was not confirmed'};
        // Observations already received can still be waiting on the relay's
        // tab lookup. They precede this confirmed pause even if delivered later.
        pausedObservations.set(tab.id, observation);
        playingTabs.delete(tab.id);
        pendingPlays.delete(tab.id);
      }
      return {ok: true, paused: true};
    });
  }

  function nativeStart(msg, sender, received) {
    const tabId = sender?.tab?.id;
    if (tabId == null || !sender.url?.startsWith(origin + '/') || msg.paused || msg.muted || msg.volume === 0) return;
    const episode = rescue;
    const matches = episode?.tabId === tabId && (episode.videoId || episode.playlist) &&
      Number.isSafeInteger(msg.playingAt) && msg.playingAt >= episode.requestedAt && msg.playingAt <= Date.now() &&
      ['media-event', 'media-sample'].includes(msg.playingSource) && matchesRescue(episode, msg, sender.url);
    // The recovery timer must see native confirmation even if an earlier
    // observation is still waiting on the ordered relay's tab lookup.
    const verified = chrome.tabs.get(tabId).then(tab => {
      if (!tab || received <= (pausedObservations.get(tabId) || 0) || tab.mutedInfo?.muted) return false;
      if (matches && rescue === episode) {
        confirmRescue(episode);
        reportRecovery(episode, 'confirmed-native');
      }
      return true;
    }, error => { warn('Native playback confirmation failed', error); return false; });
    if (matches) episode.confirming = verified;
    relay = relay.then(async () => {
      if (!(await verified)) return;
      const owner = await pickTab();
      const activePlayback = owner?.id === tabId && !owner.mutedInfo?.muted && !mediaMutedTabs.has(tabId) &&
        received > (pausedObservations.get(tabId) || 0);
      const timeZone = activePlayback ? Intl.DateTimeFormat().resolvedOptions().timeZone : undefined;
      send({...msg, activePlayback, timeZone});
    });
  }

  function requestContext(msg, sender) {
    const request = requestedPlayback, documentId = sender?.documentId;
    if ((!request?.playlistContext && !request?.albumContext && (msg.type !== 'play' || msg.outputReady !== true)) ||
        (msg.type !== 'pevent' && msg.videoVerified !== true) ||
        (msg.type === 'pevent' && !['state', 'tick', 'bye', 'ended', 'track_exit', 'volume'].includes(msg.kind))) return null;
    if (!request || request.tabId !== sender?.tab?.id || !documentId ||
        documentId === request.departingDocument || request.playbackId !== (msg.playbackId ?? null) ||
        msg.brandKnown !== true || msg.bindingConflict) return null;
    const bound = request.documentId === documentId && request.brandId === (msg.brandId || '');
    const pending = !request.documentId && Date.now() <= request.deadline;
    if (!(bound || pending)) {
      if (!pending || bound) requestedPlayback = null;
      saveContext();
      return null;
    }
    const audibleStart = !msg.paused && !msg.muted && !msg.tabMuted && msg.volume !== 0 &&
      ((msg.type === 'play' && msg.videoVerified === true && msg.outputReady === true) ||
       (msg.type === 'pevent' && (msg.kind === 'state' && msg.state === 'playing' ||
                               msg.kind === 'tick' && msg.position > 0)));
    if (!bound && !audibleStart) return null;
    request.documentId = documentId;
    request.brandId = msg.brandId || '';
    if (!bound) request.selectedVideoId = msg.videoId;
    else if (request.generated && msg.videoId && msg.videoId !== request.selectedVideoId) {
      // Native progression retains playlist context, but it is not another
      // explicit generated selection by the user.
      request.generated = false;
      saveContext();
    }
    // This is a document/account-bound candidate, not proof that the sounding
    // song belongs to the selection. YouTube can substitute recordings and
    // advance its native queue. The backend owns loose song membership checks.
    if (!bound) saveContext();
    return request;
  }

  async function relayMessage(msg, sender, received) {
    await loadContext();
    if (msg.type === 'pevent' && ['rate', 'playlist_edit', 'feedback', 'subscription', 'share_intent'].includes(msg.kind)
        && msg.brandKnown !== true) return;
    const srcTabId = sender && sender.tab && sender.tab.id;
    if (msg.type === 'playback-levels') {
      if (srcTabId == null || sender.frameId !== 0 || typeof msg.videoId !== 'string' || !/^[\w-]{11}$/.test(msg.videoId)
          || typeof msg.playId !== 'string' || !msg.playId || msg.playId.length > 128
          || !Number.isSafeInteger(msg.bucketCount) || msg.bucketCount < 1 || msg.bucketCount > 86400 * 2
          || !Array.isArray(msg.levels) || !msg.levels.length || msg.levels.length > 64
          || !msg.levels.every(row => Array.isArray(row) && row.length === 3 &&
            Number.isInteger(row[0]) && row[0] >= 0 && row[0] < msg.bucketCount &&
            row.slice(1).every(n => Number.isFinite(n) && n >= 0 && n <= 1))) return;
      const owner = await pickTab();
      if (owner?.id === srcTabId && !owner.mutedInfo?.muted)
        send({type: 'playback-levels', videoId: msg.videoId, playId: msg.playId,
          bucketCount: msg.bucketCount, levels: msg.levels});
      return;
    }
    if (msg.type === 'pevent' && msg.kind === 'listening') {
      if (srcTabId == null || !sender.url?.startsWith(origin + '/') ||
          msg.brandKnown !== true || !msg.listeningId) return;
      const tab = await chrome.tabs.get(srcTabId).catch(() => null);
      const owner = await pickTab();
      const output = !!tab && owner?.id === srcTabId && !tab.mutedInfo?.muted;
      const previous = listeningOutput.get(srcTabId);
      listeningOutput.set(srcTabId, {id: msg.listeningId, output});
      // An interval crossing a muted-tab/owner boundary is uncertain. Consume
      // its counter without counting it as heard; the next complete interval
      // resumes normally. This state is only a boundary, not the duration ledger.
      send({...msg, audibleInterval: output && previous?.id === msg.listeningId && previous.output});
      return;
    }
    const playbackState = msg.type !== 'pevent' || ['state', 'tick', 'bye', 'mixed-ended'].includes(msg.kind);
    const superseded = () => playbackState && received <= (pausedObservations.get(srcTabId) || 0);
    if (superseded()) return;
    if ((msg.type === "play" || msg.type === "now-heartbeat") && srcTabId != null) {
      msg = Object.assign({}, msg, {muted: !!msg.muted || msg.volume === 0});
      if (msg.type === "play") pendingPlays.set(srcTabId, msg);
      if (msg.muted) mediaMutedTabs.add(srcTabId);
      else mediaMutedTabs.delete(srcTabId);
      if (msg.paused || msg.muted) playingTabs.delete(srcTabId);
      else playingTabs.add(srcTabId);
      const owner = await pickTab();
      if (superseded()) return;
      playbackTabId = owner ? owner.id : null;
      if (srcTabId !== playbackTabId) return;
      msg = Object.assign({}, msg, {tabMuted: !!owner.mutedInfo?.muted,
        muted: !!msg.muted || msg.volume === 0});
      const pending = pendingPlays.get(srcTabId);
      // Retry a verified play after transport or mute recovery. A resume that
      // still needs audio evidence clears the earlier candidate above.
      if (msg.type === "now-heartbeat" && !msg.paused && !msg.muted && !owner.mutedInfo?.muted && !msg.bindingConflict &&
          msg.brandKnown && (msg.metadataVerified !== false || msg.videoVerified === true) && pending &&
          msg.videoId === pending.videoId && msg.brandId === pending.brandId && msg.playbackId === pending.playbackId) {
        msg = Object.assign({}, pending, msg, {type: "play"});
      }
      // Only audible output of the requested song/queue settles the rescue,
      // including after activation. Old navigation reports must not return focus.
      if (!msg.paused && !msg.muted && !owner.mutedInfo?.muted &&
          rescue?.timer != null && rescue.tabId === srcTabId &&
          owner.audible && msg.metadataVerified !== false && matchesRescue(rescue, msg, sender.url || owner.url)) {
        const episode = rescue;
        confirmRescue(episode);
        reportRecovery(episode, 'confirmed-heartbeat');
      }
      if (msg.type === "play" && (msg.muted || msg.tabMuted || msg.paused)) {
        msg = Object.assign({}, msg, {type: "now-heartbeat"});
      }
    }
    if (msg.type === "playback_ended") {
      if (srcTabId == null) return;
      const owner = await pickTab();
      if (superseded()) return;
      if (owner) playbackTabId = owner.id;
      if (!owner || srcTabId !== playbackTabId) return;
      send({
        type: "playback_ended",
        videoId: msg.videoId,
        playlist: msg.playlist || "",
        playbackId: msg.playbackId ?? null,
        brandId: msg.brandId || "",
        brandKnown: msg.brandKnown === true,
        outputEnded: msg.outputEnded === true,
        queueItem: msg.queueItem ?? null,
      });
      return;
    }
    if (msg.type === "pevent" && msg.kind === "mixed-ended" &&
        (srcTabId == null || srcTabId !== playbackTabId)) return;
    if (msg.type === "pevent" && ["state", "tick", "bye"].includes(msg.kind)) {
      const owner = await pickTab();
      if (superseded()) return;
      if (owner) playbackTabId = owner.id;
      if (!owner || srcTabId !== playbackTabId) return;
      // Native events can arrive before the matching now-playing heartbeat.
      // Use both their sampled media state and the last known state for legacy
      // sensors. A muted sole tab can still be selected for controls.
      if ((msg.kind === "tick" || (msg.kind === "state" && msg.state === "playing")) &&
          (owner.mutedInfo?.muted || mediaMutedTabs.has(srcTabId) ||
           msg.muted || msg.volume === 0 || msg.paused)) return;
    }
    const context = requestContext(msg, sender);
    // These are selected collection candidates, independent of Music's actual
    // queue/album. Backend membership matching decides whether a song belongs;
    // keep native identities untouched for controls and actual attribution.
    msg = {...msg, playlistContext: context?.playlistContext || undefined,
      albumContext: context?.albumContext || undefined};
    const playbackPayload = (type, extra) => ({
      type, title: msg.title, artist: msg.artist,
      metadataVerified: msg.metadataVerified !== false,
      videoVerified: msg.videoVerified === true,
      outputReady: msg.outputReady === true, ended: msg.ended === true, playbackFailure: msg.playbackFailure,
      correctingQueue: msg.correctingQueue === true,
      thumbnail: msg.thumbnail, likeStatus: msg.likeStatus, videoId: msg.videoId,
      playlist: msg.playlist || "", queueItem: msg.queueItem, albumBrowseId: msg.albumBrowseId || "",
      position: msg.position, duration: msg.duration,
      durationVideoId: msg.durationVideoId, bindingConflict: !!msg.bindingConflict,
      brandId: msg.brandId || "", paused: !!msg.paused, muted: !!msg.muted, tabMuted: !!msg.tabMuted,
      playbackId: msg.playbackId, playlistContext: msg.playlistContext, albumContext: msg.albumContext,
      ...extra,
    });
    if (msg.type === "play") {
      const generatedSelection = !!context?.generated && msg.videoVerified === true && msg.outputReady === true;
      const delivered = send(playbackPayload("play", {
        listeningId: msg.listeningId, brandKnown: msg.brandKnown,
        timeZone: msg.timeZone, generatedSelection,
      }));
      if (delivered) pendingPlays.delete(srcTabId);
    } else if (msg.type === "now-heartbeat") {
      send(playbackPayload("now-heartbeat", {
        brandKnown: msg.brandKnown === true,
      }));
    } else if (msg.type === "pevent") send(msg);
  }

  function receive(msg, sender, reply) {
    if (!msg || !["play", "now-heartbeat", "pevent", "playback_ended", "playback-levels"].includes(msg.type)) return;
    if (!sender?.url?.startsWith(origin + "/")) return;
    const received = ++observation;
    if (msg.type === 'pevent' && msg.kind === 'bye' && rescue && sender?.documentId && sender.tab?.id === rescue.tabId &&
        sender.documentId === rescue.departingDocument) {
      // Closing the previous document during a handoff still records the track's exit.
      rescue.departingDocument = null;
      msg = {...msg, continuation: true};
    }
    if (msg.type === 'pevent' && msg.kind === 'native-playing') nativeStart(msg, sender, received);
    else relay = relay.then(() => relayMessage(msg, sender, received));
    relay = relay.catch(error => warn("Playback relay failed", error));
  }

  function removed(tabId) {
    playingTabs.delete(tabId);
    mediaMutedTabs.delete(tabId);
    pendingPlays.delete(tabId);
    pausedObservations.delete(tabId);
    listeningOutput.delete(tabId);
    if (requestedPlayback?.tabId === tabId) { requestedPlayback = null; saveContext(); }
    if (playbackTabId === tabId) {
      playbackTabId = null;
      relay = relay.then(() => send({type: "player-closed"}));
    }
    if (rescue && rescue.tabId === tabId) cancelRescue();
  }

  return {pickTab, navigate, stageNavigate, next, stageNext, playPause, stagePlayPause,
    pauseForTv, refreshView, receive, removed, cancelRescue, tick,
    get drained() { return relay; }};
}
