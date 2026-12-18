// MV3 bootstrap: construct modules, wire explicit interfaces, and own Chrome lifecycle listeners.
// Factories register no listeners and perform no work until called here.
importScripts("worker/config.js", "worker/music_tabs.js", "worker/sensors.js", "worker/ratings.js", "worker/intents.js",
  "worker/playback.js", "worker/requests.js", "worker/playlists.js", "worker/radio.js", "worker/site.js", "worker/setup.js", "worker/transport.js",
  "worker/audio_capture.js", "worker/audio_sampler.js", "worker/audio_collection.js");

const tuneConsole = (() => {
  const warn = createBridgeWarnings();
  const tabs = createMusicTabs({origin: TC_CONFIG.musicOrigin,
    inject: id => sensors.inject(id), pingContent: id => sensors.pingContent(id)});
  const sensors = createSensors({version: TC_CONFIG.sensorVersion,
    revision: TC_CONFIG.sensorRevision, receiverRevision: TC_CONFIG.receiverRevision, warn,
    send: frame => transport.send(frame), suppressBeforeUnload: tabs.suppressBeforeUnload});
  const playback = createPlayback({origin: TC_CONFIG.musicOrigin, appOrigin: TC_CONFIG.appOrigin,
    musicTabs: tabs, sensors, send: frame => { audioCollection.observe(frame); return transport.send(frame); }, warn,
    radioSession: {
      cancelTab: tabId => radio.cancelTab(tabId),
    }});
  const requests = createRequestForwarder({origin: TC_CONFIG.musicOrigin, tabs, sensors});
  let playlists;
  const radio = createRadioSession({pickTab: playback.pickTab, warn,
    report: frame => transport.send(frame),
    hasPendingPlaylist: playlist => playlists?.hasPending?.(playlist) === true});
  playlists = createPlaylistRequirements({requests, origin: TC_CONFIG.musicOrigin, warn,
    report: frame => transport.send(frame),
    onReconciled: playlist => { void radio.reconciled(playlist); },
    onSettled: playlist => { void radio.settled(playlist); }});
  const songRatings = createSongRatings({requests, origin: TC_CONFIG.musicOrigin, warn,
    pickTab: playback.pickTab, report: frame => transport.send(frame)});
  const site = createSiteIntegration({appOrigin: TC_CONFIG.appOrigin, connected: () => transport.connected});
  const setup = createSetupIntegration({musicOrigin: TC_CONFIG.musicOrigin,
    connected: () => transport.connected, openPlayer: site.openPlayer});
  const audioCapture = createAudioCapture({appOrigin: TC_CONFIG.appOrigin, pickTab: playback.pickTab});
  const audioCollection = createAudioCollection({appOrigin: TC_CONFIG.appOrigin, capture: audioCapture});

  // Serialize control-frame state transitions in strict arrival order so a
  // navigate cannot wipe a following radio-session or override pause-for-tv,
  // while keeping slow HTTP RPC forwarding (requests.handle) concurrent.
  let controlQueue = Promise.resolve();
  function serializeControl(stage, execute = null) {
    const staged = controlQueue.catch(() => {}).then(stage);
    controlQueue = staged;
    return execute ? staged.then(execute) : staged;
  }

  // A completed refresh retires the worker retry, but the tab continues
  // enforcing the saved order. Release both on Stop without pausing Music.
  async function releaseQueue(disconnected = false) {
    await radio.cancel();
    const musicTabs = await tabs.list();
    await Promise.allSettled(musicTabs.map(tab => radio.cancelTab(tab.id, disconnected)));
  }

  async function dispatch(frame) {
    if (frame?.type === 'ensure-playlist-items' && !('id' in frame)) {
      await serializeControl(() => playlists.ensure(frame));
      return;
    }
    if (frame?.type === 'rate-song' && !('id' in frame)) {
      await serializeControl(() => songRatings.rate(frame));
      return;
    }
    if (frame && frame.type === "navigate") {
      await serializeControl(async () => {
        if (frame.continuation !== true) await releaseQueue();
        return playback.stageNavigate(frame.url, frame.radioLaunchId, frame.continuation === true,
          frame.generatedSelection === true, frame.playbackId, frame.playlistContext, frame.albumContext);
      }, run => run());
      return;
    }
    if (frame?.type === 'radio-session') {
      if (frame.stop) return serializeControl(() => releaseQueue());
      // A selected stream is intent, not a handshake. The companion applies
      // its boundary/update locally; independent player events report reality.
      await serializeControl(() => radio.stage(frame),
        () => radio.tick().catch(error => warn('Queue update failed', error)));
      return;
    }
    if (frame && frame.type === "playpause") {
      await serializeControl(() => playback.stagePlayPause(frame), run => run());
      return;
    }
    if (frame && frame.type === "refresh-view") {
      await serializeControl(() => {}, () => playback.refreshView(frame.playlist));
      return;
    }
    if (frame?.type === 'next') {
      // Commands and observations are independent. Keep browser validation and
      // execution here; the app follows the resulting media events, not a reply.
      const desired = frame.targetVideoId && frame.targetPlaylist ? {
        targetVideoId: frame.targetVideoId,
        targetPlaylist: frame.targetPlaylist,
        targetIndex: frame.targetIndex,
        videoIds: frame.videoIds,
        videoIdGroups: frame.videoIdGroups,
      } : null;
      await serializeControl(() => playback.stageNext(frame.videoId, frame.brandId, frame.ratingAdvance,
        frame.playlist, frame.queueIndex, desired),
        run => run().catch(error => warn('Next failed', error)));
      return;
    }
    if (frame?.type === "pause-for-tv") {
      let result;
      try {
        result = await serializeControl(async () => {
          await radio.cancel();
          return playback.pauseForTv();
        });
      } catch (e) { result = {ok: false, error: String(e)}; }
      if ('id' in frame) return {id: frame.id, status: 200, body: JSON.stringify(result)};
      return;
    }
    return requests.handle(frame);
  }

  let queueReleased = false;
  const transport = createBridgeTransport({url: TC_CONFIG.bridgeUrl, dispatch, warn,
    onStatus: () => {
      // One release per outage, including a worker waking up offline.
      // An active backend sends its current queue again after reconnect.
      if (transport.connected) queueReleased = false;
      else if (!queueReleased) {
        queueReleased = true;
        void serializeControl(() => releaseQueue(true)).catch(error => warn('Queue release failed', error));
      }
      site.publish(); setup.publish();
    },
    onOpen: async () => { await sensors.probe(); sensors.resync(); playback.tick(); radio.tick(); playlists.tick(); songRatings.tick(); }});

  chrome.runtime.onMessage.addListener(site.receive);
  chrome.runtime.onMessageExternal?.addListener(site.receivePlayer);
  chrome.runtime.onMessage.addListener(setup.receive);
  chrome.runtime.onMessage.addListener(playback.receive);
  chrome.runtime.onConnectExternal?.addListener(port => {
    if (!audioCollection.connect(port)) port.disconnect();
  });
  chrome.tabs.onRemoved.addListener(id => { playback.removed(id); sensors.removed(id); });
  chrome.tabs.onUpdated.addListener((id, info, tab) => {
    if (info.status === "complete" && tab.url?.startsWith(TC_CONFIG.musicOrigin + "/")) {
      sensors.probe(); playback.tick(); radio.tick(); playlists.tick(); songRatings.tick();
    }
  });
  chrome.alarms.create("bridge-keepalive", {periodInMinutes: 0.4});
  chrome.alarms.onAlarm.addListener(() => {
    transport.connect(); sensors.probe(); audioCollection.tick(); playlists.tick(); songRatings.tick(); playback.tick(); radio.tick();
  });
  chrome.runtime.onStartup.addListener(transport.connect);
  chrome.runtime.onInstalled.addListener(transport.connect);
  chrome.runtime.onInstalled.addListener(sensors.injectAll);
  chrome.runtime.onInstalled.addListener(site.publish);
  chrome.runtime.onInstalled.addListener(setup.onInstalled);
  chrome.runtime.onEnabled?.addListener(setup.openDestination);
  chrome.runtime.onStartup.addListener(site.publish);
  setup.install();
  playlists.tick();
  songRatings.tick();
  playback.tick();
  radio.tick();
  transport.connect();
  return {tabs, sensors, playback, requests, playlists, songRatings, radio, site, setup, transport, audioCapture, audioCollection};
})();
