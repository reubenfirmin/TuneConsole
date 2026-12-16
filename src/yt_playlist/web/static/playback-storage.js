(() => {
  if (window.playbackStorage) return;

  const {LOCAL_AUDIO_PREFIX, UNPLAYABLE_REASONS, addAudibleRange, submitListen} = window.playbackSources;
  const QUEUE_KEY = 'tuneconsole.playback.queue';
  const LISTEN_KEY_PREFIX = 'tuneconsole.playback.listen.';

  function createListenLedger({getCurrentListen, onCheckpoint}) {
    const pendingListens = new Map();
    const listenRequests = new Set();
    const listenRetryCount = new Map();
    const listenTimers = new Map();

    async function deliver(capture) {
      const entry = pendingListens.get(capture);
      if (!entry || listenRequests.has(capture)) return;
      clearTimeout(listenTimers.get(capture));
      listenTimers.delete(capture);
      listenRequests.add(capture);
      const result = await submitListen(entry.mediaUrl, entry.pending);
      listenRequests.delete(capture);
      if (pendingListens.get(capture) !== entry) return deliver(capture);
      if (result === 'accepted' || result === 'rejected') {
        pendingListens.delete(capture);
        listenRetryCount.delete(capture);
        try {
          if (window.localStorage.getItem(LISTEN_KEY_PREFIX + capture) === JSON.stringify(entry))
            window.localStorage.removeItem(LISTEN_KEY_PREFIX + capture);
        } catch (error) {
          console.debug('Could not clear delivered local listening evidence', error);
        }
        const listen = getCurrentListen();
        if (listen?.pending === entry.pending) {
          delete listen.pending;
          onCheckpoint();
        }
      } else {
        const failures = (listenRetryCount.get(capture) ?? 0) + 1;
        listenRetryCount.set(capture, failures);
        const timer = setTimeout(() => {
          listenTimers.delete(capture);
          void deliver(capture);
        }, Math.min(60000, 1000 * 2 ** (failures - 1)));
        listenTimers.set(capture, timer);
      }
    }

    function remember(listen) {
      if (!listen?.pending) return;
      const capture = listen.pending.capture;
      const entry = {mediaUrl: listen.mediaUrl, pending: listen.pending};
      pendingListens.set(capture, entry);
      try {
        window.localStorage.setItem(LISTEN_KEY_PREFIX + capture, JSON.stringify(entry));
      } catch (error) {
        console.debug('Could not retain local listening evidence', error);
      }
      void deliver(capture);
    }

    function load() {
      if (!window.localStorage) return;
      try {
        for (let index = 0; index < window.localStorage.length; index++) {
          const key = window.localStorage.key(index);
          if (!key?.startsWith(LISTEN_KEY_PREFIX)) continue;
          const entry = JSON.parse(window.localStorage.getItem(key));
          if (entry?.mediaUrl?.startsWith(LOCAL_AUDIO_PREFIX) && entry.pending?.capture === key.slice(LISTEN_KEY_PREFIX.length))
            pendingListens.set(entry.pending.capture, entry);
        }
      } catch (error) {
        console.debug('Could not restore local listening evidence', error);
      }
    }

    function retryAll() {
      for (const capture of pendingListens.keys()) void deliver(capture);
    }

    function observeRange(current, {range, ended, duration}) {
      const {listen, entry} = current;
      if (!listen || (!range && !ended) || listen.completed) return;
      const generated = entry.generated === true;
      if (listen.sent && !generated) return;
      if (range) listen.ranges = addAudibleRange(listen.ranges, ...range);
      const audible = listen.ranges.reduce((total, [start, end]) => total + end - start, 0);
      if (audible > 0) listen.startedAt ??= Date.now() / 1000 - audible;
      const trackDuration = entry.duration > 0
        ? entry.duration
        : (Number.isFinite(duration) && duration > 0 ? duration : 0);
      if (!(trackDuration > 0)) return;
      const completed = generated && ended && audible >= trackDuration * .85;
      if (!completed && (listen.sent || audible < Math.min(30, trackDuration / 2))) return;
      listen.sent = true;
      listen.completed = completed;
      listen.pending = {
        capture: listen.id, recording: entry.recordingReference, audible, playlist: entry.playlistId ?? null,
        generated, completed, timezone: Intl.DateTimeFormat().resolvedOptions().timeZone,
      };
      remember(listen);
      onCheckpoint();
    }

    function clearTimers() {
      for (const timer of listenTimers.values()) clearTimeout(timer);
      listenTimers.clear();
    }

    return {
      load,
      has: capture => pendingListens.has(capture),
      remember,
      retryAll,
      deliver,
      observeRange,
      clearTimers,
    };
  }

  function restoreQueueState(listenLedger) {
    let entries = [];
    let current = null;
    try {
      const saved = JSON.parse(window.localStorage.getItem(QUEUE_KEY));
      if (!Array.isArray(saved?.entries) || !Number.isSafeInteger(saved.index) || !saved.entries[saved.index] ||
          !saved.entries.every(entry =>
            (Number.isSafeInteger(entry?.playlistId) && entry.playlistId > 0 &&
             Number.isSafeInteger(entry.occurrenceId) && entry.occurrenceId > 0) ||
            (entry?.source === 'local' ? entry.mediaUrl?.startsWith('/local-audio/') :
              entry?.source === 'youtube' && typeof entry.videoId === 'string'))) {
        return {entries, current, hasPauseRequested: false, pauseRequested: false};
      }
      entries = saved.entries;
      const position = Number.isFinite(saved.position) && saved.position > 0 ? saved.position : 0;
      let entry = saved.entries[saved.index];
      if (position && entry.occurrenceId && typeof saved.videoId === 'string') {
        entry = {...entry, source: 'youtube', videoId: saved.videoId, mediaUrl: undefined};
      } else if (position && (entry.verifiedVideoId || entry.occurrenceId) &&
                 saved.mediaUrl?.startsWith('/local-audio/')) {
        entry = {...entry, mediaUrl: saved.mediaUrl};
      }
      if (saved.listen?.pending) {
        if (!listenLedger.has(saved.listen.pending.capture)) listenLedger.remember(saved.listen);
        delete saved.listen.pending;
        window.localStorage.setItem(QUEUE_KEY, JSON.stringify(saved));
      }
      const unplayed = saved.unplayed === true && UNPLAYABLE_REASONS.has(saved.unplayedReason);
      current = {entry, index: saved.index, playbackId: saved.playbackId, paused: true, restored: true,
        continuation: saved.continuation === true, position, listen: saved.listen, radioExit: saved.radioExit,
        pauseFromPresence: saved.pauseFromPresence === true,
        pauseFromFailure: saved.pauseFromFailure === true,
        unplayed,
        unplayedReason: unplayed ? saved.unplayedReason : undefined,
        // A saved timeout from an older document is still not a reason to
        // skip. Restore its occurrence and await the actual player instead.
        continuationPending: saved.continuationPending === true && (!saved.unplayed || unplayed)};
      // Output presentation stays provisional until a fresh observation.
      // That display state is not a listener's Pause command:
      // YouTube can finish this song while the new document is still loading.
      // A local audio element dies with its document. A restored local queue
      // must offer Play, even if the old tab closed while it was sounding.
      return {
        entries,
        current,
        hasPauseRequested: true,
        pauseRequested: entry.source === 'local' || saved.pauseRequested === true,
      };
    } catch (error) {
      console.debug('Could not restore the playback queue', error);
      return {entries: [], current: null, hasPauseRequested: false, pauseRequested: false};
    }
  }

  function checkpointQueueState(current, entries, pauseRequested) {
    try {
      if (current) {
        const {entry, index, position, continuation, listen, playbackId} = current;
        window.localStorage.setItem(QUEUE_KEY, JSON.stringify({
          entries, index, position, continuation, playbackId,
          continuationPending: current.continuationPending === true, radioExit: current.radioExit,
          unplayed: current.unplayed === true,
          unplayedReason: current.unplayedReason,
          pauseRequested, pauseFromPresence: current.pauseFromPresence === true,
          pauseFromFailure: current.pauseFromFailure === true,
          mediaUrl: entry.mediaUrl, videoId: entry.videoId,
          listen: listen && {...listen, pending: undefined},
        }));
      } else {
        window.localStorage.removeItem(QUEUE_KEY);
      }
    } catch (error) {
      console.debug('Could not save the playback queue', error);
    }
  }

  window.playbackStorage = {
    QUEUE_KEY,
    LISTEN_KEY_PREFIX,
    createListenLedger,
    restoreQueueState,
    checkpointQueueState,
  };
})();
