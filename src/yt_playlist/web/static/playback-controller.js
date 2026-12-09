// YouTube commands are one-way intents. The extension owns their execution;
// Now Playing only updates presentation, never preparation or command retries.
// Only a YouTube/local source crossing may monitor output to prevent overlap.
(() => {
  if (window.playbackController) return;
  const queueKey = 'tuneconsole.playback.queue';
  const listenKeyPrefix = 'tuneconsole.playback.listen.';
  const localAudioPrefix = '/local-audio/';
  // Capture the executing asset once. Navigation can advertise newer assets
  // while deliberately retaining this controller and its playing output.
  const clientAsset = document.currentScript?.src || 'embedded-controller';
  const unplayableReasons = new Set(['media_decode', 'media_unsupported', 'youtube_unplayable',
    'Radio occurrence has no playable source']);

  class UnplayableOccurrence extends Error {}

  function matchesYouTubePlayback(sample, videoId, playbackId, requireToken = false) {
    if (!sample?.video_id) return false;
    // YouTube can substitute a video within the document opened for this
    // occurrence. The app-issued playback token identifies that request; the
    // requested video ID alone cannot identify its actual output or ending.
    // Legacy observations without a token still require the exact video.
    // This transport identity never establishes a catalog recording association.
    if (playbackId && sample.playback_id) return sample.playback_id === playbackId;
    return !requireToken && sample.video_id === videoId;
  }

  function newCaptureId() {
    const bytes = crypto.getRandomValues(new Uint8Array(16));
    bytes[6] = (bytes[6] & 15) | 64;
    bytes[8] = (bytes[8] & 63) | 128;
    const hex = [...bytes].map(byte => byte.toString(16).padStart(2, '0')).join('');
    return [hex.slice(0, 8), hex.slice(8, 12), hex.slice(12, 16), hex.slice(16, 20), hex.slice(20)].join('-');
  }

  function addAudibleRange(ranges, start, end) {
    const combined = [...ranges, [start, end]].sort((a, b) => a[0] - b[0]);
    const merged = [];
    for (const [from, to] of combined) {
      const last = merged.at(-1);
      if (last && from <= last[1]) last[1] = Math.max(last[1], to);
      else merged.push([from, to]);
    }
    return merged.slice(0, 64);
  }

  async function submitListen(mediaUrl, data) {
    for (let attempt = 0; attempt < 3; attempt++) {
      try {
        const response = await fetch('/playback/local-listen/' + mediaUrl.slice(localAudioPrefix.length), {
          method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(data),
          signal: AbortSignal.timeout(3500), keepalive: true,
        });
        if (response.ok) return 'accepted';
        if (response.status >= 400 && response.status < 500 && response.status !== 429) return 'rejected';
      } catch (error) {
        console.debug('Could not confirm local listening evidence', error);
      }
      if (attempt < 2) await new Promise(resolve => setTimeout(resolve, 400 * (attempt + 1)));
    }
    return 'retry';
  }

  class PlaybackController {
    #entries = [];
    #current = null;
    #tail = Promise.resolve();
    #starting = null;
    #refill = null;
    #continuationRetry = null;
    #continuationFailures = 0;
    #selection = 0;
    #pauseRequested = false;
    #releaseOwner = null;
    #ownerRequest = null;
    #handoffChannel = null;
    #pendingOperations = 0;
    #nativeAction = null;
    #radioLaunches = new Map();
    #playingSlot = null;
    #pendingListens = new Map();
    #listenRequests = new Set();
    #listenRetryCount = new Map();
    #listenTimers = new Map();
    #sources;
    #report;
    #rememberQueue;

    constructor({local, youtube = youtubeSource(), report, rememberQueue = false} = {}) {
      this.#sources = {local, youtube};
      this.#report = report ?? (state => window.dispatchEvent(new CustomEvent('playback-state', {detail: state})));
      this.#rememberQueue = rememberQueue;
      if (typeof BroadcastChannel === 'function') {
        this.#handoffChannel = new BroadcastChannel('tuneconsole-playback-handoff');
        this.#handoffChannel.addEventListener('message', ({data}) => {
          if (data?.kind !== 'release' || !data.id || !this.#releaseOwner) return;
          // The old owner confirms silence before the clicked tab can start its
          // replacement. A failed source stop retains the lock and gets no reply.
          void this.stop().then(() => {
            window.tvPlaybackControls?.release();
            this.#releaseIfIdle();
            if (!this.#releaseOwner) this.#handoffChannel.postMessage({kind: 'released', id: data.id});
          });
        });
      }
      this.#loadPendingListens();
      if (rememberQueue) {
        this.#restore();
        window.addEventListener('pagehide', () => {
          for (const timer of this.#listenTimers.values()) clearTimeout(timer);
          this.#listenTimers.clear();
          if (this.#current && !this.#current.restored) this.#checkpoint();
          this.#commandEvent(this.#current, 'playback_ended');
        });
        window.addEventListener('storage', event => {
          if (event.key !== queueKey || this.#releaseOwner || (this.#current && !this.#current.restored)) return;
          this.#restore();
          this.#report(this.state());
        });
      }
      window.addEventListener('radio-state', ({detail}) => {
        if (detail?.active === false && detail.episode_id && this.#current?.restored === true &&
            this.#current.entry?.radio?.episode_id === detail.episode_id) {
          this.#entries = [];
          this.#current = null;
          this.#publish();
        }
      });
      window.addEventListener('tv-playback-state', () => this.#releaseIfIdle());
      window.addEventListener('online', () => this.#retryPendingListens());
      window.addEventListener('local-song-metadata-updated', ({detail}) => {
        const {localId, ...metadata} = detail;
        const matches = entry => entry?.source === 'local' && entry.mediaUrl === localAudioPrefix + localId;
        for (const entry of this.#entries) {
          if (matches(entry)) Object.assign(entry, metadata);
        }
        if (matches(this.#current?.entry)) {
          Object.assign(this.#current.entry, metadata);
          this.#publish();
        } else if (this.#current) {
          this.#checkpoint();
        }
      });
      this.#retryPendingListens();
    }

    #loadPendingListens() {
      if (!window.localStorage) return;
      try {
        for (let index = 0; index < window.localStorage.length; index++) {
          const key = window.localStorage.key(index);
          if (!key?.startsWith(listenKeyPrefix)) continue;
          const entry = JSON.parse(window.localStorage.getItem(key));
          if (entry?.mediaUrl?.startsWith(localAudioPrefix) && entry.pending?.capture === key.slice(listenKeyPrefix.length))
            this.#pendingListens.set(entry.pending.capture, entry);
        }
      } catch (error) {
        console.debug('Could not restore local listening evidence', error);
      }
    }

    #rememberListen(listen) {
      if (!listen?.pending) return;
      const capture = listen.pending.capture;
      const entry = {mediaUrl: listen.mediaUrl, pending: listen.pending};
      this.#pendingListens.set(capture, entry);
      try {
        window.localStorage.setItem(listenKeyPrefix + capture, JSON.stringify(entry));
      } catch (error) {
        console.debug('Could not retain local listening evidence', error);
      }
      void this.#deliverListen(capture);
    }

    #retryPendingListens() {
      for (const capture of this.#pendingListens.keys()) void this.#deliverListen(capture);
    }

    #restore() {
      this.#entries = [];
      this.#current = null;
      try {
        const saved = JSON.parse(window.localStorage.getItem(queueKey));
        if (!Array.isArray(saved?.entries) || !Number.isSafeInteger(saved.index) || !saved.entries[saved.index] ||
            !saved.entries.every(entry =>
              (Number.isSafeInteger(entry?.playlistId) && entry.playlistId > 0 &&
               Number.isSafeInteger(entry.occurrenceId) && entry.occurrenceId > 0) ||
              (entry?.source === 'local' ? entry.mediaUrl?.startsWith('/local-audio/') :
                entry?.source === 'youtube' && typeof entry.videoId === 'string'))) return;
        this.#entries = saved.entries;
        const position = Number.isFinite(saved.position) && saved.position > 0 ? saved.position : 0;
        let entry = saved.entries[saved.index];
        if (position && entry.occurrenceId && typeof saved.videoId === 'string') {
          entry = {...entry, source: 'youtube', videoId: saved.videoId, mediaUrl: undefined};
        } else if (position && (entry.verifiedVideoId || entry.occurrenceId) &&
                   saved.mediaUrl?.startsWith('/local-audio/')) {
          entry = {...entry, mediaUrl: saved.mediaUrl};
        }
        if (saved.listen?.pending) {
          if (!this.#pendingListens.has(saved.listen.pending.capture)) this.#rememberListen(saved.listen);
          delete saved.listen.pending;
          window.localStorage.setItem(queueKey, JSON.stringify(saved));
        }
        const unplayed = saved.unplayed === true && unplayableReasons.has(saved.unplayedReason);
        this.#current = {entry, index: saved.index, playbackId: saved.playbackId, paused: true, restored: true,
          continuation: saved.continuation === true, position, listen: saved.listen,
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
        this.#pauseRequested = entry.source === 'local' || saved.pauseRequested === true;
      } catch (error) {
        console.debug('Could not restore the playback queue', error);
      }
    }

    #checkpoint() {
      if (!this.#rememberQueue) return;
      try {
        if (this.#current) {
          const {entry, index, position, continuation, listen, playbackId} = this.#current;
          window.localStorage.setItem(queueKey, JSON.stringify({entries: this.#entries, index, position, continuation, playbackId,
            continuationPending: this.#current.continuationPending === true,
            unplayed: this.#current.unplayed === true,
            unplayedReason: this.#current.unplayedReason,
            pauseRequested: this.#pauseRequested, pauseFromPresence: this.#current.pauseFromPresence === true,
            pauseFromFailure: this.#current.pauseFromFailure === true,
            mediaUrl: entry.mediaUrl, videoId: entry.videoId,
            listen: listen && {...listen, pending: undefined}}));
        } else {
          window.localStorage.removeItem(queueKey);
        }
      } catch (error) {
        console.debug('Could not save the playback queue', error);
      }
    }

    #enqueue(operation) {
      const task = this.#tail.then(operation);
      this.#tail = task.catch(() => {});
      return task;
    }

    #manage(operation) {
      return this.#enqueue(async () => {
        try {
          return await operation();
        } catch (error) {
          console.warn('Playback command failed', error);
          this.#publish(error);
          return false;
        }
      });
    }

    #clearContinuationRetry() {
      if (this.#continuationRetry !== null) clearTimeout(this.#continuationRetry);
      this.#continuationRetry = null;
    }

    #deferRadioContinuation(current, retry = true) {
      current.started = false;
      current.paused = true;
      current.continuationPending = true;
      this.#publish();
      if (!retry || this.#pauseRequested) return;
      this.#clearContinuationRetry();
      const selection = this.#selection;
      const delay = Math.min(30000, 1500 * 2 ** Math.min(this.#continuationFailures++, 5));
      this.#continuationRetry = setTimeout(() => {
        this.#continuationRetry = null;
        if (selection === this.#selection && this.#current === current && !this.#pauseRequested)
          void this.#advance(current, true);
      }, delay);
    }

    #publish(error) {
      this.#checkpoint();
      this.#report({...this.state(), error});
      this.#publishPlayingSlot();
      this.#releaseIfIdle();
    }

    #publishPlayingSlot() {
      const selected = this.#current?.entry;
      const entry = Number.isSafeInteger(selected?.playlistId) && selected.playlistId > 0 &&
        Number.isSafeInteger(selected?.occurrenceId) && selected.occurrenceId > 0 ? {
          playlistId: selected.playlistId, occurrenceId: selected.occurrenceId,
          recordingId: selected.recordingId,
          ...(selected.radio?.episode_id ? {radio: {episode_id: selected.radio.episode_id}} : {}),
        } : null;
      const identity = entry ? JSON.stringify([entry.playlistId, entry.occurrenceId, entry.radio?.episode_id ?? null]) : null;
      if (identity === this.#playingSlot) return;
      this.#playingSlot = identity;
      // This is the app queue's logical playing slot, independent of storage
      // and provider transport. A normal selection, local boundary or native
      // queue presentation adopts the same slot. Repeated presence/position
      // updates do not rotate it. Domain owners subscribe outside the player;
      // this boundary contains no Radio preparation or YouTube report protocol.
      window.dispatchEvent(new CustomEvent('queue-playing-slot', {detail: {entry}}));
    }

    #observeLocalRange(current, {range, ended}) {
      const {listen, entry} = current;
      if (!listen || (!range && !ended) || listen.completed) return;
      const generated = entry.generated === true;
      if (listen.sent && !generated) return;
      if (range) listen.ranges = addAudibleRange(listen.ranges, ...range);
      const audible = listen.ranges.reduce((total, [start, end]) => total + end - start, 0);
      const completed = generated && ended && audible >= entry.duration * .85;
      if (!completed && (listen.sent || audible < Math.min(30, entry.duration / 2))) return;
      listen.sent = true;
      listen.completed = completed;
      listen.pending = {
        capture: listen.id, recording: entry.recordingReference, audible, playlist: entry.playlistId ?? null,
        generated, completed, timezone: Intl.DateTimeFormat().resolvedOptions().timeZone,
      };
      this.#rememberListen(listen);
      this.#checkpoint();
    }

    async #deliverListen(capture) {
      const entry = this.#pendingListens.get(capture);
      if (!entry || this.#listenRequests.has(capture)) return;
      clearTimeout(this.#listenTimers.get(capture));
      this.#listenTimers.delete(capture);
      this.#listenRequests.add(capture);
      const result = await submitListen(entry.mediaUrl, entry.pending);
      this.#listenRequests.delete(capture);
      if (this.#pendingListens.get(capture) !== entry) return this.#deliverListen(capture);
      if (result === 'accepted' || result === 'rejected') {
        this.#pendingListens.delete(capture);
        this.#listenRetryCount.delete(capture);
        try {
          if (window.localStorage.getItem(listenKeyPrefix + capture) === JSON.stringify(entry))
            window.localStorage.removeItem(listenKeyPrefix + capture);
        } catch (error) {
          console.debug('Could not clear delivered local listening evidence', error);
        }
        const listen = this.#current?.listen;
        if (listen?.pending === entry.pending) {
          delete listen.pending;
          this.#checkpoint();
        }
      } else {
        const failures = (this.#listenRetryCount.get(capture) ?? 0) + 1;
        this.#listenRetryCount.set(capture, failures);
        const timer = setTimeout(() => {
          this.#listenTimers.delete(capture);
          void this.#deliverListen(capture);
        }, Math.min(60000, 1000 * 2 ** (failures - 1)));
        this.#listenTimers.set(capture, timer);
      }
    }

    #commandEvent(current, kind) {
      if (current?.entry.source !== 'local' || !current.started) return;
      const localId = current.entry.localId || (current.entry.mediaUrl?.startsWith('/local-audio/')
        ? current.entry.mediaUrl.slice('/local-audio/'.length) : null);
      if (!localId) return;
      current.commandCapture ??= newCaptureId();
      void fetch('/commands/local-playback', {method: 'POST', headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({capture: current.commandCapture, local_id: localId, kind,
          position: current.position ?? null, duration: current.entry.duration ?? null}),
        signal: AbortSignal.timeout(3500), keepalive: true})
        .catch(error => console.debug('Local command event unavailable', error));
    }

    async #move(index, nextEntries = this.#entries, position = 0, continuation = false) {
      const selection = this.#selection;
      let entry = nextEntries[index];
      const previous = this.#current;
      const resuming = index === previous?.index && nextEntries === this.#entries;
      if (!resuming && previous?.started && previous.entry.source === 'local') {
        if (!previous.commandExited && entry) this.#commandEvent(previous, 'skip');
        if (!entry) this.#commandEvent(previous, 'playback_ended');
      }
      if (position > 0 && entry?.verifiedVideoId && previous?.entry.mediaUrl) {
        entry = {...entry, mediaUrl: previous.entry.mediaUrl};
      }
      const checkRemote = !previous || previous.checkRemote || previous.restored;
      if (previous?.acquiredAt !== undefined)
        await this.#releaseSource(previous, {handoff: previous.entry.source !== entry?.source && !!entry});
      if (selection !== this.#selection) return;
      this.#entries = nextEntries;
      this.#current = entry ? {entry, index, paused: true, position, continuation} : null;
      if (!this.#current || this.#pauseRequested) {
        if (this.#current) this.#current.checkRemote = true;
        this.#publish();
        return;
      }
      const start = this.#current;
      let source = this.#sources[entry.source];
      this.#starting = new AbortController();
      const signal = this.#starting.signal;
      this.#publish();
      try {
        // Saved occurrences keep their recording and order. Flexible entries
        // can use another exact copy; an explicit source choice needs the
        // listener's decision if it becomes unavailable.
        let resolveUrl, params;
        if (entry.occurrenceId && !entry.guestRadio) {
          resolveUrl = `/playback/playlist/${entry.playlistId}/${entry.occurrenceId}`;
          params = new URLSearchParams();
          if (entry.requestedSource && entry.requestedSource !== 'all') {
            params.set('source', entry.requestedSource);
          }
          if (position > 0 && previous?.entry.mediaUrl) {
            params.set('media_id', previous.entry.mediaUrl.slice('/local-audio/'.length));
          } else if (position > 0 && previous?.entry.videoId) {
            params.set('video_id', previous.entry.videoId);
          }
        } else if (entry.verifiedVideoId) {
          const alternative = encodeURIComponent(entry.verifiedVideoId);
          resolveUrl = `/playback/local-alternative/${alternative}`;
          params = new URLSearchParams({
            media_id: entry.mediaUrl.slice('/local-audio/'.length),
            recording_id: entry.verifiedRecordingId,
            resume: position > 0,
          });
        }
        if (resolveUrl) {
          const response = await fetch(`${resolveUrl}?${params}`, {
            cache: 'no-store', signal: AbortSignal.any([signal, AbortSignal.timeout(3500)]),
          });
          if (!response.ok) throw new Error('Playback source could not be checked');
          const resolved = (await response.json()).entry;
          signal.throwIfAborted();
          if (!resolved && entry.occurrenceId) {
            if (entry.radio) throw new UnplayableOccurrence('Radio occurrence has no playable source');
            if (entry.sourceChoiceRequired) {
              const choice = entry;
              this.#current = null;
              this.#publish();
              const dispatched = typeof CustomEvent === 'function'
                ? window.dispatchEvent(new CustomEvent('playlist-source-choice-needed', {
                    cancelable: true,
                    detail: {playlistId: choice.playlistId, occurrence: choice.occurrenceId, title: choice.title},
                  }))
                : true;
              if (dispatched) {
                window.location.assign(`/playlist/${choice.playlistId}?source=${choice.occurrenceId}`);
              }
              return;
            }
            // A missing source does not authorize consuming saved songs. Keep
            // this occurrence for Retry or one explicit Next. Radio alone owns
            // automatic recovery through its continuation endpoint above.
            throw new Error('Playback source is unavailable');
          }
          if (!resolved || (position > 0 && !entry.occurrenceId && resolved.mediaUrl !== entry.mediaUrl)) {
            throw new Error('Playback source is unavailable');
          }
          const {recordingKey, generated, radio, listeningChoice, radioLaunchId, mixLaunchId, playbackIntentId} = entry;
          start.entry = entry = {recordingKey, generated, radio, listeningChoice, radioLaunchId, mixLaunchId,
            playbackIntentId, ...resolved};
        }
        if (entry.source === 'local') {
          if (entry.recordingReference && entry.duration > 0) {
            const listen = previous?.listen;
            start.listen = resuming && Array.isArray(listen?.ranges) && listen.mediaUrl === entry.mediaUrl &&
              listen.recording === entry.recordingReference ? listen : {
                id: newCaptureId(), mediaUrl: entry.mediaUrl, recording: entry.recordingReference, ranges: [],
              };
            if (start.listen.pending) this.#rememberListen(start.listen);
          }
          this.#sources.local ??= localSource(progress => {
            const current = this.#current;
            if (current?.entry.source !== 'local' || !current.started) return;
            const previousInterval = Math.floor(current.position / 5);
            current.position = progress.position;
            this.#observeLocalRange(current, progress);
            if (Math.floor(current.position / 5) !== previousInterval) this.#checkpoint();
            window.dispatchEvent(new CustomEvent('playback-local-progress', {detail: progress}));
          });
        }
        source = this.#sources[entry.source];
        start.checkRemote = checkRemote && entry.source === 'local';
        if (start.checkRemote) {
          await this.#sources.youtube.pauseIfPlaying?.();
          start.checkRemote = false;
        }
        signal.throwIfAborted();
        start.acquiredAt = performance.now();
        const started = await source.start(entry, () => {
          if (!signal.aborted) {
            this.#commandEvent(start, 'play_complete');
            start.commandExited = true;
            this.#advance(start, true);
          }
        }, signal, error => {
          if (!signal.aborted) this.#sourceFailure(start, error);
        }, position, continuation, () => {
          if (!signal.aborted) this.#advance(start, true, true);
        }, playbackId => {
          if (this.#current !== start || signal.aborted) return;
          // A document can leave after /play accepts this request but before
          // output is ready. Retain its transport identity for the next page.
          start.playbackId = playbackId;
          start.awaitingOutput = true;
          this.#checkpoint();
        }, observation => this.#nativeYouTube(start, observation),
        nextEntries[index + 1]?.source === 'local' || entry.localAfter === true);
        start.playbackId = started?.playbackId;
        // This preallocated ID belongs only to the initial dispatch. Later
        // explicit replays must acquire a new request identity.
        delete start.entry.playbackIntentId;
        if (entry.source === 'youtube' && started?.videoId) {
          start.entry = {...entry, videoId: started.videoId};
        }
        signal.throwIfAborted();
        const paused = this.#pauseRequested;
        if (paused) await source.setPaused(true);
        signal.throwIfAborted();
        // Dispatch completion is not playback. Release the command queue now;
        // the independent observer marks YouTube output as started later.
        start.awaitingOutput = started?.pending === true && !start.started;
        start.started = !start.awaitingOutput;
        if (!resuming && start.started) this.#commandEvent(start, 'now_playing');
        if (entry.source === 'youtube') window.playbackStatus?.refresh();
        start.paused = start.awaitingOutput || paused;
        source.reportProgress?.();
      } catch (error) {
        if (signal.aborted) {
          if (start.acquiredAt !== undefined) await source.stop();
        } else if (error instanceof UnplayableOccurrence && entry.radio?.episode_id && entry.occurrenceId) {
          // An unavailable song is neither a listen nor a listener Pause. Only
          // Radio chooses its successor, including after a lost append reply.
          if (start.acquiredAt !== undefined) await source.stop({pause: false});
          delete start.acquiredAt;
          start.unplayed = true;
          start.unplayedReason = error.message;
          console.info('On Air occurrence could not play', {
            occurrenceId: entry.occurrenceId, playbackId: start.playbackId, videoId: entry.videoId,
            reason: error.message,
          });
        } else {
          await this.#stopFailed(start);
          throw error;
        }
      } finally {
        this.#starting = null;
      }
      if (start.unplayed && selection === this.#selection && !this.#pauseRequested) {
        return this.#continue(start, true, false, selection);
      }
      this.#publish();
    }

    async #releaseSource(current, {handoff = false} = {}) {
      // Source handoffs deliberately pause the outgoing audio. Its heartbeat
      // must not turn that internal pause into a request to pause the queue.
      // Explicit Pause commands still update #pauseRequested immediately.
      current.releasing = true;
      try {
        await this.#sources[current.entry.source].stop({handoff});
      } finally {
        current.releasing = false;
      }
    }

    async #stopFailed(current) {
      this.#commandEvent(current, 'playback_ended');
      current.started = false;
      current.paused = true;
      current.failed = true;
      current.pauseFromFailure = !this.#pauseRequested;
      this.#pauseRequested = true;
      // A failed observation does not establish that remote audio stopped or
      // belongs to us. Release its observer without sending a pause command.
      if (current.acquiredAt !== undefined) await this.#sources[current.entry.source].stop({pause: false});
    }

    #sourceFailure(current, error) {
      this.#manage(async () => {
        if (this.#current !== current || this.#pauseRequested) return;
        if (error instanceof UnplayableOccurrence && current.entry.radio?.episode_id) {
          // Only a verified media failure authorizes skipping an unplayed
          // occurrence. Missing or late observations never do.
          await this.#sources.youtube.stop({pause: false});
          delete current.acquiredAt;
          current.awaitingOutput = false;
          current.unplayed = true;
          current.unplayedReason = error.message;
          return this.#continue(current, true, false, this.#selection);
        }
        if (!current.started) return;
        await this.#stopFailed(current);
        throw error;
      });
    }

    #advance(observed, automatic = false, reconcileRemoteEnd = false) {
      const selection = this.#selection;
      this.#clearContinuationRetry();
      return this.#manage(() => this.#continue(observed, automatic, reconcileRemoteEnd, selection));
    }

    async #continue(observed, automatic, reconcileRemoteEnd, selection) {
      const current = this.#current;
      if (selection !== this.#selection || !current || current !== observed || (automatic && current.failed)) return;
      if (automatic && current.contextPaused) return;
      if (automatic && current.awaitingNative) return;
      // Native completion can be preceded by a paused heartbeat. Once the
      // song is confirmed finished, that observation must not pause its
      // successor. An explicit listener Pause clears pauseFromPresence.
      if (automatic && current.pauseFromPresence) this.#pauseRequested = false;
      if (reconcileRemoteEnd) {
        try {
          // An older receiver cannot identify which occurrence ended. Before
          // leaving it, confirm every YouTube tab is paused so a stale end
          // cannot leave audio playing over the next queue entry.
          await this.#releaseSource(current, {handoff: true});
        } catch (error) {
          await this.#stopFailed(current);
          throw error;
        }
        if (selection !== this.#selection || this.#current !== current) return;
        if (this.#pauseRequested) {
          current.started = false;
          current.paused = true;
          this.#publish();
          return;
        }
      }
      const index = current.index + 1;
      let entries = this.#entries;
      const {playlistId, occurrenceId, radio, guestRadio} = current.entry;
      // Radio owns its future. Ask after every occurrence so a stream or
      // tuning change can replace unplayed songs without restarting audio.
      if (guestRadio || radio || (index === entries.length && occurrenceId)) {
        const request = this.#refill = new AbortController();
        try {
          let batch;
          for (let attempt = 0; attempt < (radio ? 3 : 1); attempt++) {
            const signal = AbortSignal.any([request.signal, AbortSignal.timeout(radio ? 10000 : 3500)]);
            try {
              let response;
              if (guestRadio) {
                response = await fetch('/share/continue', {
                  method: 'POST', headers: {'Content-Type': 'application/json'},
                  body: JSON.stringify({session: guestRadio.session, occurrence: guestRadio.occurrence}), signal,
                });
              } else if (radio) {
                response = await fetch('/radio/continue', {
                  method: 'POST', headers: {'Content-Type': 'application/json', 'X-Playback-Client': clientAsset},
                  body: JSON.stringify({episode_id: radio.episode_id, occurrence_id: occurrenceId,
                    ...(current.unplayed ? {unplayed: true, unplayed_reason: current.unplayedReason} : {})}), signal,
                });
              } else {
                const params = new URLSearchParams({after: occurrenceId});
                if (current.entry.requestedSource && current.entry.requestedSource !== 'all') {
                  params.set('source', current.entry.requestedSource);
                }
                response = await fetch(`/playback/playlist/${playlistId}/continuation?${params}`,
                  {cache: 'no-store', signal});
              }
              if (selection !== this.#selection) return;
              if (!response.ok) throw new Error('Queue continuation unavailable');
              const result = await response.json();
              if (request.signal.aborted || selection !== this.#selection || this.#current !== current) return;
              if (radio && result.ok !== true) {
                // A stale episode or occurrence is not an empty future queue.
                window.dispatchEvent(new CustomEvent('radio-state', {detail: result}));
                if (automatic) this.#deferRadioContinuation(current,
                  !result.episode_id || result.episode_id === radio.episode_id && result.active !== false);
                return;
              }
              if (!Array.isArray(result.entries)) throw new Error('Queue continuation has no entries');
              batch = result.entries;
              this.#continuationFailures = 0;
              break;
            } catch (error) {
              if (request.signal.aborted || selection !== this.#selection) return;
              if (radio && attempt < 2) {
                await new Promise(resolve => setTimeout(resolve, 400 * (attempt + 1)));
                continue;
              }
              if (!radio) throw error;
              // The server may have committed the append before this reply
              // failed. Keep the occurrence so Next can retry the same ID.
              console.debug('Radio continuation deferred', error);
              if (automatic) this.#deferRadioContinuation(current);
              return;
            }
          }
          if (selection !== this.#selection) return;
          if (guestRadio || radio) entries = [...entries.slice(0, index), ...batch];
          else {
            const queued = new Set(entries.map(entry => entry.occurrenceId));
            entries = [...entries, ...batch.filter(entry => !queued.has(entry.occurrenceId))];
          }
        } catch (error) {
          if (request.signal.aborted || selection !== this.#selection) return;
          await this.#stopFailed(current);
          throw error;
        } finally {
          this.#refill = null;
        }
      }
      if (selection !== this.#selection || this.#current !== current) return;
      if (automatic && current.nativePlaylist && occurrenceId && !current.unplayed &&
          !reconcileRemoteEnd && current.entry.source === 'youtube' && entries[index]?.source === 'youtube') {
        // The companion already has the desired successor and handles Music's
        // native boundary. Disarm any local-crossing poll and adopt its
        // independent playing observation instead of racing with Play.
        this.#entries = entries;
        this.#followYouTubeBoundary(current);
        current.awaitingNative = true;
        this.#publish();
        return;
      }
      if (selection === this.#selection && this.#current === current) return this.#move(index, entries, 0, true);
    }

    async #leaveRadio(nextEpisode) {
      let episode = this.#current?.entry.radio?.episode_id;
      if (!episode && !nextEpisode) {
        // A fresh tab has no local queue, but On Air can still own playback on
        // the server. Resolve that episode before another source takes over.
        const response = await fetch('/radio/status', {signal: AbortSignal.timeout(3500)});
        if (!response.ok) throw new Error('Radio handoff was not confirmed');
        const state = await response.json();
        if (state.active) episode = state.episode_id;
      }
      if (!episode || episode === nextEpisode) return;
      // Replacing On Air ends its session as well as its audio queue. Keep this
      // in the shared player so files and YouTube have the same lifecycle.
      const response = await fetch('/radio/stop', {method: 'POST',
        headers: {'Content-Type': 'application/json'}, body: JSON.stringify({episode_id: episode}),
        signal: AbortSignal.timeout(3500)});
      if (!response.ok) throw new Error('Radio handoff was not confirmed');
      const state = await response.json();
      if (!state.ok) throw new Error('Radio handoff was not confirmed');
      window.dispatchEvent(new CustomEvent('radio-state', {detail: state}));
    }

    play(items, index = 0, onBusy) {
      return this.#whileOwned(() => {
        this.#cancelPendingRadioLaunch(items[index]?.radioLaunchId);
        const selection = ++this.#selection;
        this.#clearContinuationRetry();
        this.#continuationFailures = 0;
        this.#starting?.abort();
        this.#refill?.abort();
        this.#pauseRequested = false;
        return this.#manage(async () => {
          if (selection !== this.#selection) return;
          await this.#leaveRadio(items[index]?.radio?.episode_id);
          if (selection !== this.#selection) return;
          window.tvPlaybackControls?.release();
          return this.#move(index, [...items]);
        });
      }, onBusy, true);
    }

    newIntentId() { return newCaptureId().replaceAll('-', ''); }

    async startGenerated(tracks, launchId, name, playbackIntentId) {
      this.#cancelPendingRadioLaunch();
      const selection = ++this.#selection;
      this.#starting?.abort();
      this.#refill?.abort();
      const response = await fetch('/home/generate/seed', {method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({tracks, launch_id: launchId, name}),
        signal: AbortSignal.timeout(10000)});
      const seed = response.ok && await response.json();
      if (!seed?.ok || selection !== this.#selection) return null;
      const entry = seed.entry;
      // The caller supplied the intent ID, so the save request can carry it
      // without waiting for this dispatch.
      await this.play([{...entry, mixLaunchId: launchId, ...(playbackIntentId ? {playbackIntentId} : {})}]);
      const current = this.#current;
      return current?.entry.mixLaunchId === launchId && !current.failed
        ? {playbackId: current.playbackId, capture: current.commandCapture} : null;
    }

    attachGenerated(launchId, entries) {
      const current = this.#current, saved = entries?.[0];
      if (!current || current.entry.mixLaunchId !== launchId || !saved ||
          (saved.recordingId && current.entry.recordingId
            ? saved.recordingId !== current.entry.recordingId
            : saved.videoId !== current.entry.videoId || saved.mediaUrl !== current.entry.mediaUrl)) return false;
      // Keep the sounding source, observation token and local listening
      // capture. Saving the rest of the mix never replays the first song.
      current.entry = {...saved, ...current.entry, playlistId: saved.playlistId,
        occurrenceId: saved.occurrenceId, playbackContext: saved.playbackContext};
      this.#entries = [current.entry, ...entries.slice(1)];
      current.index = 0;
      this.#followYouTubeBoundary(current);
      this.#publish();
      return true;
    }

    #pruneRadioLaunches() {
      if (this.#radioLaunches.size <= 32) return;
      for (const [id, launch] of this.#radioLaunches) {
        if (this.#radioLaunches.size <= 32) break;
        if (launch.finished || launch.cancelled || launch.selection !== this.#selection) {
          this.#radioLaunches.delete(id);
        }
      }
    }

    #cancelPendingRadioLaunch(keepId) {
      for (const [launchId, launch] of this.#radioLaunches) {
        if (launchId === keepId || launch.finished || launch.cancelled || launch.selection !== this.#selection) continue;
        launch.cancelled = true;
        // A newer explicit choice cancels the application job, independently
        // of observations. Cancellation never pauses the newer source.
        void fetch('/radio/stop', {method: 'POST', headers: {'Content-Type': 'application/json'},
          body: JSON.stringify({launch_id: launchId}), signal: AbortSignal.timeout(8000)})
          .catch(error => console.debug('Superseded Radio launch cancellation unavailable', error));
      }
    }

    #attachRadioLaunch(launchId, state) {
      const current = this.#current, saved = state.entries?.[0];
      if (!state.ok || !saved || !current || current.entry.radioLaunchId !== launchId) return;
      if (saved.recordingId !== current.entry.recordingId) throw new Error('Radio seed changed');
      // A saved job result supplies identity, never another playback command.
      // Keep the dispatched source, token, position and local listening capture.
      current.entry = {...saved, ...current.entry, playlistId: saved.playlistId,
        occurrenceId: saved.occurrenceId, playbackContext: saved.playbackContext, radio: saved.radio};
      current.index = 0;
      this.#entries = [current.entry, ...state.entries.slice(1)];
      this.#followYouTubeBoundary(current);
      this.#publish();
    }

    async #finishRadioLaunch(launchId, state) {
      const launch = this.#radioLaunches.get(launchId);
      if (launch && (launch.cancelled || launch.selection !== this.#selection))
        return {launch_id: launchId, pending: false, ok: false, cancelled: true};
      if (state.pending || state.launch_outcome === 'uncertain') return state;
      if (launch) launch.finished = true;
      if (state.ok && state.entries?.length && launch?.kind === 'playlist' && !launch.sent) {
        // Playlist launches have not dispatched a seed. Complete this original
        // selection once, even if its POST response was lost. This flag tracks
        // our sent intent, never an extension completion or media observation.
        launch.sent = true;
        const entries = state.entries.map(entry => ({...entry, radioLaunchId: launchId}));
        await this.play(entries);
        launch.selection = this.#selection;
        if (this.#current?.entry.radioLaunchId !== launchId)
          return {launch_id: launchId, pending: false, ok: false, cancelled: true};
      } else this.#attachRadioLaunch(launchId, state);
      return state;
    }

    async reconcileRadioLaunch(launchId, request = {}) {
      // An interrupted POST has an unknown outcome. Read the original job;
      // retrying Play or resubmitting preparation would create a second launch.
      if (!this.#radioLaunches.has(launchId)) {
        this.#radioLaunches.set(launchId, {
          selection: this.#selection, kind: request.playlist_id != null ? 'playlist' : 'seed',
          sent: this.#current?.entry.radioLaunchId === launchId,
        });
        this.#pruneRadioLaunches();
      }
      const response = await fetch('/radio/launch/' + encodeURIComponent(launchId), {
        cache: 'no-store', signal: AbortSignal.timeout(8000),
      });
      if (!response.ok) throw new Error('Radio launch state unavailable');
      const state = await response.json();
      return this.#finishRadioLaunch(launchId, state);
    }

    async cancelRadioLaunch(launchId) {
      const response = await fetch('/radio/stop', {method: 'POST',
        headers: {'Content-Type': 'application/json'}, body: JSON.stringify({launch_id: launchId}),
        signal: AbortSignal.timeout(8000)});
      if (!response.ok) throw new Error('Radio cancellation was not confirmed');
      const state = await response.json();
      if (state?.ok !== true || typeof state.active !== 'boolean')
        throw new Error('Missing Radio stop receipt');
      // This confirms cancellation of the application job, not media output.
      // A newer selection must not send the same confirmed Stop again. Lost
      // or rejected receipts retain the job so its original ID can be retried.
      const launch = this.#radioLaunches.get(launchId);
      if (launch) launch.cancelled = true;
      return state;
    }

    async startRadio(request, onBusy) {
      const post = async (path, data) => {
        const response = await fetch(path, {method: 'POST', signal: AbortSignal.timeout(45000),
          headers: {'Content-Type': 'application/json'}, body: JSON.stringify(data)});
        if (!response.ok) throw new Error('Radio request was not confirmed');
        return response.json();
      };
      if (this.#radioLaunches.has(request.launch_id)) return this.reconcileRadioLaunch(request.launch_id);
      if (request.playlist_id != null) {
        this.#cancelPendingRadioLaunch();
        const selection = ++this.#selection;
        this.#radioLaunches.set(request.launch_id, {selection, kind: 'playlist', sent: false});
        this.#pruneRadioLaunches();
        try {
          return await this.#finishRadioLaunch(request.launch_id, await post('/radio/start', request));
        } catch (error) {
          if (selection !== this.#selection) return {ok: false};
          return this.reconcileRadioLaunch(request.launch_id);
        }
      }

      // Dispatch the known seed before preparing its session. Its app-owned
      // request ID exists before HTTP dispatch, so neither a lost /play receipt
      // nor a YouTube heartbeat gates preparation or causes an audio replay.
      // Source-crossing silence remains part of the short source handoff.
      let current = this.#current;
      if (!request.launch_id || current?.entry.radioLaunchId !== request.launch_id) {
        this.#cancelPendingRadioLaunch();
        const selection = ++this.#selection;
        const seed = await post('/radio/seed', request);
        if (!seed.ok) return seed;
        // Resolving a source must not overtake a newer song chosen meanwhile.
        if (selection !== this.#selection) return {ok: false};
        await this.play([{...seed.entry, radioLaunchId: request.launch_id,
          playbackIntentId: newCaptureId().replaceAll('-', '')}], 0, onBusy);
        current = this.#current;
      }
      if (!current || this.#pauseRequested || current.failed || this.#starting ||
          current.entry.radioLaunchId !== request.launch_id) {
        return {ok: false};
      }
      const selection = this.#selection;
      this.#radioLaunches.set(request.launch_id, {selection, kind: 'seed', sent: true});
      this.#pruneRadioLaunches();
      let state;
      try {
        // The seed plays from its own one-song playlist. Start adopts that
        // exact playlist instead of saving and creating a second one.
        state = await post('/radio/start', {...request, recording_key: current.entry.recordingKey,
          seed_playback_id: current.playbackId || current.listen?.id || current.commandCapture,
          ...(Number.isSafeInteger(current.entry.playlistId) && current.entry.generated
            ? {seed_playlist_id: current.entry.playlistId} : {})});
      } catch (error) {
        if (selection !== this.#selection) return {ok: false};
        return this.reconcileRadioLaunch(request.launch_id);
      }
      state = await this.#finishRadioLaunch(request.launch_id, state);
      window.dispatchEvent(new CustomEvent('radio-state', {detail: state}));
      return state;
    }

    #setPaused(paused) {
      if (this.#current) {
        this.#current.pauseFromPresence = false;
        this.#current.pauseFromFailure = false;
      }
      this.#pauseRequested = paused;
      if (paused) this.#clearContinuationRetry();
      if (!paused && this.#current?.continuationPending) return this.#advance(this.#current, true);
      if (this.#starting) {
        if (paused) this.#starting.abort();
        this.#publish();
      }
      const target = this.#current;
      const command = {};
      if (target) target.pauseCommand = command;
      return this.#manage(async () => {
        const current = this.#current;
        if (!current || current !== target || this.#pauseRequested !== paused) return;
        if (current.contextPaused && !paused) {
          // Resuming the retained playlist is a new explicit selection. A
          // transport Play would merely resume Music's unrelated actual song.
          return this.#move(current.index, this.#entries, current.position, current.continuation);
        }
        if (current.awaitingOutput && paused) {
          // A dispatched Play may still be executing in the extension. Stop
          // that intent even though no playing heartbeat has arrived yet.
          await this.#releaseSource(current);
          current.awaitingOutput = false;
          current.started = false;
          current.paused = true;
          this.#publish();
          return true;
        }
        if (!current.started && !current.awaitingOutput && !paused) {
          window.tvPlaybackControls?.release();
          return this.#move(current.index, this.#entries, current.position, current.continuation);
        }
        if (current.restored && paused && current.entry.source === 'youtube') {
          // Pause must reach the existing output even before its first status
          // response, rather than treating the provisional paused UI as proof.
          this.#adoptYouTube(current);
        } else if (current.paused === paused) {
          this.#publish();
          return;
        }
        if (!paused && current.entry.source === 'local') {
          window.tvPlaybackControls?.release();
          await this.#sources.youtube.pauseIfPlaying?.();
          current.acquiredAt = performance.now();
        }
        try {
          await this.#sources[current.entry.source].setPaused(paused, current.playbackId);
        } catch (error) {
          if (!paused && current.entry.radio && error instanceof UnplayableOccurrence &&
              this.#current === current && !this.#pauseRequested) {
            // A failed, identified resume is different from missing telemetry.
            // Silence the old output before asking Radio for its next song.
            await this.#releaseSource(current);
            current.unplayed = true;
            current.unplayedReason = error.message;
            return this.#continue(current, true, false, this.#selection);
          }
          throw error;
        }
        current.paused = paused;
        this.#publish();
        return true;
      }).finally(() => {
        if (target?.pauseCommand === command) delete target.pauseCommand;
      });
    }

    stop() {
      this.#cancelPendingRadioLaunch();
      const selection = ++this.#selection;
      this.#clearContinuationRetry();
      this.#continuationFailures = 0;
      this.#starting?.abort();
      this.#refill?.abort();
      return this.#manage(() => {
        if (selection === this.#selection) return this.#move(this.#entries.length);
      });
    }

    seek(seconds) {
      const current = this.#current;
      return this.#manage(async () => {
        if (!current || this.#current !== current || !Number.isFinite(seconds)) return;
        if (!current.started) {
          const duration = current.entry.duration;
          current.position = Math.max(0, Math.min(seconds, Number.isFinite(duration) ? duration : seconds));
          this.#publish();
          return;
        }
        const position = await this.#sources[current.entry.source].seek?.(seconds);
        if (Number.isFinite(position)) {
          current.position = position;
          this.#checkpoint();
          window.playbackStatus?.refresh();
        } else if (current.entry.source === 'youtube') {
          const duration = current.entry.duration;
          current.position = Math.max(0, Math.min(seconds, Number.isFinite(duration) ? duration : seconds));
          this.#checkpoint();
          window.playbackStatus?.refresh();
        }
      });
    }

    #hasLocalSuccessor(current) {
      return this.#entries[current.index + 1]?.source === 'local' || current.entry.localAfter === true;
    }

    #followYouTubeBoundary(current) {
      if (current.entry.source !== 'youtube') return;
      // Worker results can reveal a local successor after the seed dispatch.
      // Arm only that source crossing; attaching identity never replays audio.
      this.#sources.youtube.adopt?.(current.entry, () => this.#advance(current, true), current.playbackId,
        this.#hasLocalSuccessor(current), () => this.#advance(current, true, true),
        sample => this.#nativeYouTube(current, sample));
    }

    #adoptYouTube(current, playbackId = current.playbackId, observedAt = performance.now()) {
      current.playbackId = playbackId;
      this.#followYouTubeBoundary(current);
      current.restored = false;
      current.awaitingOutput = false;
      current.awaitingNative = false;
      current.started = true;
      current.acquiredAt = observedAt;
    }

    #nativeYouTube(current, observation) {
      const playing = observation.playing;
      if (this.#pauseUnrelatedYouTube(current, observation)) return true;
      if (this.#current === current && observation.connected &&
          matchesYouTubePlayback(playing, current.entry.videoId, current.playbackId)) {
        const contextEntry = this.#nativeContextEntry(current, playing);
        if (contextEntry) {
          current.nativePlaylist = playing.playlist_ytm_id;
          const localAfter = contextEntry.localAfter === true;
          if (localAfter !== (current.entry.localAfter === true)) {
            current.entry = {...current.entry, localAfter};
            this.#followYouTubeBoundary(current);
          }
        }
        if (current.awaitingOutput && !this.#pauseRequested && !current.pauseCommand) {
          if (playing.output_ready && playing.paused === false && !playing.ended &&
              !playing.muted && !playing.tab_muted && playing.volume !== 0 && !playing.resume_unverified) {
            current.awaitingOutput = false;
            current.started = true;
            current.paused = false;
            current.entry = {...current.entry, videoId: playing.video_id};
            if (Number.isFinite(playing.position)) current.position = playing.position;
            this.#publish();
          }
        }
      }
      if (!this.#nativeYouTubeEntry(current, observation)) return false;
      const reconcile = () => this.#manage(() => this.#adoptNativeYouTube(current, observation));
      return current.restored ? this.#whileOwned(reconcile) : reconcile();
    }

    #nativeContextEntry(current, playing) {
      if (current.entry.playlistId)
        return playing?.queue_entry?.playlistId === current.entry.playlistId ? playing.queue_entry : null;
      if (current.entry.albumId)
        return playing?.album_entry?.albumId === current.entry.albumId ? playing.album_entry : null;
      return null;
    }

    #pauseUnrelatedYouTube(current, {connected, playing}) {
      if (!connected || !playing?.video_id ||
          !(current.entry.playlistId || current.entry.albumId) ||
          playing.video_id === current.entry.videoId || this.#nativeContextEntry(current, playing)) return false;
      const audible = playing.output_ready && !playing.paused && !playing.ended &&
        !playing.muted && !playing.tab_muted && playing.volume !== 0;
      if (!audible && !playing.ended && !current.contextPaused) return false;
      // The document token identifies output, not song membership. Only the
      // backend's loose existing-song match can associate another recording
      // with this queue. Keep the saved occurrence and leave unrelated Music
      // audio alone; its later end must not advance our paused playlist.
      current.contextPaused = true;
      current.paused = true;
      current.awaitingNative = false;
      this.#clearContinuationRetry();
      this.#publish();
      return true;
    }

    #nativeYouTubeEntry(current, observation) {
      const playing = observation.playing;
      const entry = this.#nativeContextEntry(current, playing);
      if (!entry || !observation.connected || !playing.output_ready || playing.paused || playing.ended ||
          playing.muted || playing.tab_muted || entry.source !== 'youtube' || entry.videoId !== playing.video_id ||
          (entry.videoId === current.entry.videoId && entry.recordingId === current.entry.recordingId &&
            entry.actualRecordingId === current.entry.actualRecordingId &&
            entry.occurrenceId === current.entry.occurrenceId)) return null;
      if (current.entry.radio?.episode_id)
        return entry.radio?.episode_id === current.entry.radio.episode_id ? entry : null;
      const index = this.#entries.findIndex(candidate => candidate.source === 'youtube' &&
        (entry.albumId ? candidate.albumId === entry.albumId && candidate.recordingId === entry.recordingId :
          candidate.playlistId === entry.playlistId && candidate.occurrenceId === entry.occurrenceId));
      if (index < 0) return null;
      return {...this.#entries[index], videoId: entry.videoId, actualRecordingId: entry.actualRecordingId};
    }

    #adoptNativeYouTube(current, observation) {
      const entry = this.#nativeYouTubeEntry(current, observation);
      if (!entry) return false;
      if (this.#current !== current || this.#starting || current.releasing || current.pauseCommand ||
          (this.#pauseRequested && !current.pauseFromPresence)) return true;
      this.#clearContinuationRetry();
      // YouTube has already advanced inside the same document and playlist.
      // Adopt that exact saved occurrence without acquiring another owner.
      const playing = observation.playing;
      const savedIndex = this.#entries.findIndex(candidate => entry.albumId ?
        candidate.albumId === entry.albumId && candidate.recordingId === entry.recordingId :
        candidate.occurrenceId === entry.occurrenceId && candidate.playlistId === entry.playlistId);
      const index = savedIndex >= 0 ? savedIndex :
        (entry.occurrenceId === current.entry.occurrenceId ? current.index : current.index + 1);
      this.#entries = savedIndex >= 0 ?
        this.#entries.map((candidate, position) => position === index ? {...entry, nativeOccurrence: true} : candidate) :
        [...this.#entries.slice(0, index), {...entry, nativeOccurrence: true}];
      const next = this.#current = {entry: this.#entries[index], index, paused: false,
        position: Number.isFinite(playing.position) ? playing.position : 0, continuation: true};
      this.#pauseRequested = false;
      this.#adoptYouTube(next, playing.playback_id, performance.now());
      this.#publish();
      return true;
    }

    observeYouTube(data, requestedAt) {
      const local = this.#current;
      const retained = data.resumable_player;
      const playing = data.connected && (data.now_playing ||
        (retained?.ended === true && retained.paused === true && retained.playback_id &&
          Number.isFinite(retained.snapshot_age) && retained.snapshot_age < 300 ? retained : null));
      const age = playing?.snapshot_age;
      if (local?.entry.source === 'youtube') {
        if (!this.#starting && !local.releasing && !local.pauseCommand &&
            Number.isFinite(age) && age >= 0 && age < 8 &&
            (local.acquiredAt === undefined || requestedAt - age * 1000 >= local.acquiredAt) &&
            this.#pauseUnrelatedYouTube(local, {connected: data.connected, playing})) return;
        // A heartbeat can still describe the state before an in-flight Play or
        // Pause. Its response must not replace the listener's pending intent.
        // An observation carrying this dispatch's exact playback_id cannot have
        // come from an earlier playback before local.acquiredAt, even if HTTP
        // latency pushes requestedAt - age * 1000 earlier than local.acquiredAt.
        const matchingPlayback = Boolean(local.playbackId && playing?.playback_id === local.playbackId);
        if (this.#starting || local.releasing || local.pauseCommand ||
            (!local.started && this.#pauseRequested && !local.restored && playing?.ended !== true) ||
            (!matchesYouTubePlayback(playing, local.entry.videoId, local.playbackId,
              !data.now_playing || local.failed || local.pauseFromFailure) &&
              !this.#nativeYouTubeEntry(local, {connected: data.connected, playing})) ||
            typeof playing.paused !== 'boolean' ||
            !Number.isFinite(age) || age < 0 || age >= (data.now_playing ? 8 : 300) ||
            (!matchingPlayback && local.acquiredAt !== undefined && requestedAt - age * 1000 < local.acquiredAt)) return;
        const reconcile = async () => {
          if (this.#current !== local || this.#starting) return;
          const recovering = local.failed || local.pauseFromFailure;
          if (recovering && playing.ended !== true &&
              (!local.pauseFromFailure || playing.video_id !== local.entry.videoId ||
                !playing.output_ready || playing.paused || playing.resume_unverified ||
                playing.muted || playing.tab_muted || playing.volume === 0)) return;
          if (await this.#nativeYouTube(local, {connected: data.connected, playing})) return;
          local.contextPaused = false;
          // Initial paused/buffering samples describe an executing Play, not
          // a listener Pause. Only ready output or an explicit control ends
          // that pending intent; ordinary presence reconciliation starts then.
          if (local.awaitingOutput && playing.ended !== true) return;
          const substituted = playing.video_id !== local.entry.videoId;
          if (substituted) local.entry = {...local.entry, videoId: playing.video_id};
          // Presence changes presentation only. Native YouTube continuation
          // and execution retries belong to the extension; an end observation
          // cannot prepare a playlist, finish a command or navigate again.
          // A YouTube/local crossing has its separate source monitor below.
          if (playing.ended === true) {
            local.awaitingOutput = false;
            local.paused = true;
            if (Number.isFinite(playing.position)) local.position = playing.position;
            this.#publish();
            return;
          }
          if (playing.resume_unverified) {
            local.paused = true;
            this.#publish();
            return;
          }
          if (local.restored && !playing.output_ready) return;
          if (playing.paused && playing.output_ready === false) return;
          if (local.restored || substituted || recovering) {
            // YouTube keeps playing across a document reload. Reattach to that
            // output, including confirmation after the startup deadline. The
            // timeout's provisional pause is not a listener Pause command.
            if (recovering) {
              local.failed = false;
              local.pauseFromFailure = false;
              this.#pauseRequested = false;
            }
            this.#adoptYouTube(local, local.playbackId ?? playing.playback_id, requestedAt);
          }
          if (!this.#pauseRequested && playing.paused) local.pauseFromPresence = true;
          if (!playing.paused) local.pauseFromPresence = false;
          local.paused = this.#pauseRequested = playing.paused !== false;
          if (Number.isFinite(playing.position)) local.position = playing.position;
          this.#publish();
        };
        return local.restored ? this.#whileOwned(reconcile) : reconcile();
      }
      // Ignore heartbeats observed before the extension confirmed the pause.
      if (local?.entry.source !== 'local' || !playing?.video_id || playing.paused !== false ||
          playing.muted || playing.tab_muted || playing.volume === 0 ||
          !Number.isFinite(age) || age < 0 || !(age * 1000 < requestedAt - local.acquiredAt)) return;
      this.#starting?.abort();
      return this.#manage(() => {
        if (this.#current === local) return this.#move(this.#entries.length);
      });
    }

    state() {
      const current = this.#current;
      return current && {entry: current.entry, index: current.index, position: current.position,
        paused: current.paused, restored: current.restored === true, failed: current.failed,
        starting: !!this.#starting || current.awaitingOutput === true, pauseRequested: this.#pauseRequested,
        ...(current.entry.radio ? {upNext: this.#entries.slice(current.index + 1, current.index + 5)} : {})};
    }

    nativeStatus() {
      return this.#current?.entry.source === 'local' || window.tvPlaybackControls?.active() ?
        null : window.playbackStatus?.snapshot;
    }

    mediaState() {
      if (this.#current?.entry.source === 'local') return {...this.#current.entry, paused: this.#current.paused};
      if (window.tvPlaybackControls?.active()) return window.tvPlaybackControls.snapshot();
      const status = this.nativeStatus();
      const playing = status?.connected && !status.last_known_player &&
        (status.now_playing || (status.resumable_player?.ended !== true && status.resumable_player));
      return playing?.video_id ? playing : null;
    }

    command(action, expectedVideo) {
      const native = this.nativeStatus();
      const actual = native?.connected && native.now_playing;
      const resumable = native?.connected && !actual &&
        native.resumable_player?.ended !== true && native.resumable_player;
      const nativePlaying = actual || resumable;
      const localNext = action === 'next' && this.#current?.entry.source === 'youtube' &&
        !this.#current.contextPaused && this.#hasLocalSuccessor(this.#current) &&
        (!expectedVideo || this.#current.entry.videoId === expectedVideo) &&
        (!actual?.video_id || matchesYouTubePlayback(actual, this.#current.entry.videoId, this.#current.playbackId));
      if (!localNext && action === 'next' && actual?.video_id &&
          (!expectedVideo || actual.video_id === expectedVideo)) {
        // A YouTube Skip is an extension command, even while an app queue is
        // attached. Its song-change event will advance that queue. Do not
        // call /radio/continue or wait for a native skip acknowledgement here.
        if (this.#nativeAction) return this.#nativeAction;
        this.#nativeAction = this.#controlNative(action, native, actual)
          .catch(error => { console.debug('Skip dispatch failed', error); return false; })
          .finally(() => {
            this.#nativeAction = null;
            window.playbackStatus?.refresh();
            window.playbackStatus?.refreshSoon?.();
          });
        return this.#nativeAction;
      }
      // YouTube play/pause/toggle are one-way extension commands targeting the
      // live/resumable player below. Keep #current handling only for local audio,
      // YouTube->local crossings, canceling an unconfirmed launch, or an explicit
      // Play that starts/resumes a retained playlist without a live YouTube player.
      const current = this.#current;
      const useCurrent = current && (
        (!expectedVideo && current.entry.source === 'local') ||
        (!expectedVideo && !native) ||
        localNext || (!expectedVideo && action === 'next' && !actual?.video_id) ||
        (current.awaitingOutput && (action === 'pause' || action === 'toggle') &&
          (!expectedVideo || current.entry.videoId === expectedVideo)) ||
        (!expectedVideo && action === 'play' && (current.contextPaused || !nativePlaying?.video_id))
      );
      if (useCurrent) {
        const control = () => {
          if (action === 'next') {
            this.#starting?.abort();
            this.#pauseRequested = false;
            return this.#advance(this.#current);
          }
          return this.#setPaused(action === 'toggle' ? !this.#pauseRequested : action === 'pause');
        };
        return current.restored ? this.#whileOwned(control) : control();
      }
      const tv = window.tvPlaybackControls;
      if (tv?.active()) return (!expectedVideo || expectedVideo === tv.snapshot().video_id) && tv.command(action);
      const status = this.nativeStatus();
      if (!status || status.last_known_player) return false;
      const playing = status.connected && (status.now_playing ||
        (status.resumable_player?.ended !== true && status.resumable_player));
      if (!playing?.video_id || (expectedVideo && playing.video_id !== expectedVideo)) return false;
      if (action === 'next' && !status.now_playing) return false;
      const untargetedToggle = action === 'toggle' && !expectedVideo;
      if ((action === 'play' && playing.paused === false && !playing.resume_unverified) ||
          (action === 'pause' && playing.paused === true)) return true;
      if (this.#nativeAction) return this.#nativeAction;
      this.#nativeAction = this.#enqueue(() => {
        const current = this.nativeStatus();
        const target = current?.connected && (current.now_playing ||
          (current.resumable_player?.ended !== true && current.resumable_player));
        if (!current || current.last_known_player || !target?.video_id) return false;
        if (!untargetedToggle && (target.video_id !== playing.video_id ||
            target.playback_id !== playing.playback_id ||
            (playing.playlist_ytm_id && target.playlist_ytm_id !== playing.playlist_ytm_id) ||
            (playing.queue_item?.index != null && target.queue_item?.index !== playing.queue_item?.index))) return false;
        return this.#controlNative(action, current, target, expectedVideo);
      })
        .catch(error => { console.debug('Playback command dispatch unavailable', error); return false; })
        .finally(() => {
          this.#nativeAction = null;
          window.playbackStatus?.refresh();
          window.playbackStatus?.refreshSoon?.();
        });
      return this.#nativeAction;
    }

    async #controlNative(action, status, playing, expectedVideo = null) {
      const videoId = playing.video_id;
      const controller = new AbortController();
      const options = {method: 'POST', signal: controller.signal};
      let url = '/now-playing/next';
      let body = {videoId};
      if (action !== 'next') {
        const params = new URLSearchParams({action});
        if (action !== 'toggle' || expectedVideo) {
          params.set('videoId', expectedVideo || videoId);
          if (!status.now_playing) params.set('resume', 'true');
          if (action === 'play' && playing.playlist_ytm_id) {
            params.set('playlist', playing.playlist_ytm_id);
            if (Number.isSafeInteger(playing.queue_item?.index)) params.set('queueIndex', playing.queue_item.index);
          }
        }
        url = '/now-playing/toggle?' + params;
        body = null;
      }
      if (body) {
        options.headers = {'Content-Type': 'application/json'};
        options.body = JSON.stringify(body);
      }
      const deadline = setTimeout(() => controller.abort(), 12000);
      try {
        const response = await fetch(url, options);
        if (!response.ok || !(await response.json()).ok) throw new Error('Playback command was not admitted');
        return true;
      } finally {
        clearTimeout(deadline);
      }
    }

    async switchSource(start, {keepTV = false, radioEpisode = null} = {}) {
      return this.#whileOwned(async () => {
        const selection = ++this.#selection;
        const isCurrent = () => selection === this.#selection;
        this.#starting?.abort();
        let result;
        await this.#enqueue(async () => {
          if (!isCurrent()) throw new Error('Playback selection changed');
          await this.#leaveRadio(radioEpisode);
          if (!isCurrent()) throw new Error('Playback selection changed');
          if (this.#current) {
            try { await this.#move(this.#entries.length); }
            catch (error) { this.#publish(error); throw error; }
          }
          if (!isCurrent()) throw new Error('Playback selection changed');
          if (!keepTV) window.tvPlaybackControls?.release();
          result = start(isCurrent);
          // Native requests already use the bridge's playback intent. A newer
          // native request can supersede an older album lookup or Radio start.
          if (keepTV) await result;
        });
        return result;
      }, message => { throw new Error(message); });
    }

    playUrl(url, {signal} = {}) {
      return this.switchSource(async () => {
        const deadline = AbortSignal.timeout(12000);
        const response = await fetch('/play', {method: 'POST', headers: {'Content-Type': 'application/json'},
          body: JSON.stringify({url}), signal: signal ? AbortSignal.any([signal, deadline]) : deadline});
        if (!response.ok) throw new Error('Playback command was not admitted');
        return response.json();
      });
    }

    #acquire() {
      const locks = window.navigator?.locks;
      if (this.#releaseOwner) return true;
      // Web Locks enforces one audible owner across documents. Without it,
      // starting independently in each tab would permit duplicate playback.
      if (!locks) return false;
      this.#ownerRequest ??= new Promise((resolve, reject) => {
        locks.request('tuneconsole-playback', {ifAvailable: true}, lock => {
          if (!lock) return resolve(false);
          return new Promise(release => {
            this.#releaseOwner = release;
            resolve(true);
          });
        }).catch(reject);
      }).finally(() => { this.#ownerRequest = null; });
      return this.#ownerRequest;
    }

    #requestHandoff() {
      const channel = this.#handoffChannel;
      if (!channel) return Promise.resolve();
      const id = crypto.randomUUID();
      return new Promise(resolve => {
        const finish = () => {
          clearTimeout(timeout);
          channel.removeEventListener('message', received);
          resolve();
        };
        const received = ({data}) => {
          if (data?.kind === 'released' && data.id === id) finish();
        };
        const timeout = setTimeout(finish, 5000);
        channel.addEventListener('message', received);
        channel.postMessage({kind: 'release', id});
      });
    }

    async #whileOwned(operation, onBusy, handoff = false) {
      this.#pendingOperations++;
      try {
        let owned = await this.#acquire();
        if (!owned && handoff && this.#handoffChannel && window.navigator?.locks) {
          await this.#requestHandoff();
          owned = await this.#acquire();
        }
        return await (owned ? operation() : onBusy?.(window.navigator?.locks
          ? 'Playback is open in another TuneConsole tab.'
          : 'Use Chrome on localhost to play this track.'));
      } finally {
        this.#pendingOperations--;
        this.#releaseIfIdle();
      }
    }

    #releaseIfIdle() {
      if (this.#pendingOperations || (this.#current && !this.#current.restored) || window.tvPlaybackControls?.active()) return;
      const release = this.#releaseOwner;
      this.#releaseOwner = null;
      release?.();
    }
  }

  function localSource(progress) {
    const audio = document.body.appendChild(document.createElement('audio'));
    let lastAudible = null;
    function reportProgress() {
      if (audio.getAttribute('src') && Number.isFinite(audio.duration)) {
        const position = audio.currentTime;
        const now = performance.now();
        const audible = (!audio.paused || audio.ended) && !audio.seeking && !audio.muted && audio.volume > 0;
        const previous = lastAudible;
        lastAudible = audible ? {now, position} : null;
        const distance = previous ? position - previous.position : 0;
        const range = previous && audible && distance > 0 &&
          distance <= (now - previous.now) / 1000 * audio.playbackRate + 0.3 ? [previous.position, position] : null;
        progress({position, duration: audio.duration, range, ended: audio.ended});
      }
    }
    audio.addEventListener('timeupdate', reportProgress);
    audio.addEventListener('ended', reportProgress);
    for (const event of ['pause', 'seeking', 'volumechange', 'waiting', 'ratechange']) {
      audio.addEventListener(event, () => { lastAudible = null; });
    }
    let ended = null;
    let failed = null;
    async function play(signal) {
      let timer;
      let abort;
      try {
        await Promise.race([audio.play(), new Promise((_, reject) => {
          timer = setTimeout(() => reject(new Error('Local audio startup timed out')), 10000);
          abort = () => reject(signal.reason);
          signal?.addEventListener('abort', abort, {once: true});
        })]);
      } finally {
        clearTimeout(timer);
        signal?.removeEventListener('abort', abort);
      }
    }
    return {
      reportProgress,
      async start(entry, onEnded, signal, onFailure, position) {
        lastAudible = null;
        ended = onEnded;
        failed = () => onFailure(audio.error || new Error('Local audio failed'));
        audio.addEventListener('ended', ended, {once: true});
        audio.addEventListener('error', failed, {once: true});
        audio.src = entry.mediaUrl;
        if (position > 0) audio.currentTime = position;
        await play(signal);
      },
      async setPaused(paused) {
        if (paused) audio.pause();
        else await play();
      },
      seek(seconds) {
        if (Number.isFinite(audio.duration) && Number.isFinite(seconds)) {
          lastAudible = null;
          audio.currentTime = Math.max(0, Math.min(seconds, audio.duration));
          return audio.currentTime;
        }
      },
      async stop() {
        if (ended) audio.removeEventListener('ended', ended);
        if (failed) audio.removeEventListener('error', failed);
        ended = null;
        failed = null;
        audio.pause();
        audio.removeAttribute('src');
        audio.load();
      },
    };
  }

  function youtubeSource() {
    let entry = null;
    let interval = null;
    let watching = null;
    async function get(path, options = {}, signal) {
      const deadline = AbortSignal.timeout(10000);
      const response = await fetch(path, {...options,
        signal: AbortSignal.any([deadline, options.signal, signal].filter(Boolean))});
      if (!response.ok) throw new Error('YouTube Music did not respond.');
      return response.json();
    }
    async function observe(signal) {
      const sample = await get('/bridge/track-end', {}, signal);
      return sample;
    }
    async function command(path, options) {
      const result = await get(path, {method: 'POST', ...options});
      if (!result.ok) {
        const error = new Error(result.error || 'YouTube Music command was not admitted.');
        error.rejected = result.control_rejected === true;
        error.pending = result.pending === true;
        throw error;
      }
      return result;
    }
    async function seek(position) {
      const params = new URLSearchParams({videoId: entry.videoId, position});
      return (await command('/now-playing/seek?' + params)).position;
    }
    let watchTarget = null;
    function followBoundary(next, onEnded, playbackId, boundary = false, onUncertainEnd, onNative) {
      if (boundary && watching && !watching.signal.aborted &&
          watchTarget?.videoId === next?.videoId && watchTarget?.playbackId === playbackId) {
        entry = next;
        return;
      }
      watching?.abort();
      watching = null;
      watchTarget = null;
      clearTimeout(interval);
      entry = next;
      // This is the sole YouTube completion monitor: a following local file
      // cannot start until remote output ends and the source handoff silences
      // YouTube. Ordinary YouTube queues have no application completion loop.
      if (!boundary) return;
      watching = new AbortController();
      watchTarget = {videoId: next?.videoId, playbackId};
      const watchSignal = watching.signal;
      let uncertain = null;
      let uncertainDeadline = 0;
      let uncertainSequence = 0;
      let ended = false;
      const watch = async () => {
        let observation;
        try {
          observation = await observe(AbortSignal.any([watchSignal, AbortSignal.timeout(3000)]));
          if (watchSignal.aborted) return;
          if (await onNative?.(observation)) return;
          if (watchSignal.aborted) return;
          const end = observation.last_end;
          if (!ended && observation.connected && end?.video_id === next.videoId &&
              matchesYouTubePlayback(end, next.videoId, playbackId, !!playbackId)) {
            ended = true;
            onEnded();
          }
          const playing = observation.playing;
          const matching = matchesYouTubePlayback(playing, next.videoId, playbackId);
          if (!ended && observation.connected && playing?.ended === true &&
              playing.video_id === next.videoId && matching) {
            ended = true;
            onEnded();
          }
          const reported = observation.uncertain_end;
          if (observation.connected && reported?.sequence > uncertainSequence &&
              reported.video_id === next.videoId &&
              matchesYouTubePlayback(reported, next.videoId, playbackId, true)) {
            if (!uncertain) uncertainDeadline = performance.now() + 8000;
            uncertain = reported;
            uncertainSequence = reported.sequence;
          }
          if (uncertain && observation.connected && observation.seen_at > uncertain.seen_at &&
              matching &&
              playing.output_ready && playing.paused === false && !playing.muted && !playing.tab_muted) {
            uncertain = null;
          }
        } catch (error) {
          if (watchSignal.aborted) return;
          console.debug('YouTube playback observation deferred', error);
        }
        if (uncertain && performance.now() >= uncertainDeadline) {
          // Reconcile an unresolved end through the serialized coordinator;
          // it confirms remote audio is stopped before advancing the queue.
          onUncertainEnd?.();
          return;
        }
        // A throttled tab or lost bridge can resume without restarting audio.
        // Missing telemetry alone never advances the queue or changes playback.
        // Poll briskly near track end or uncertain state; relax mid-song.
        const current = observation?.playing;
        let delay = 150;
        if (!uncertain && current && current.paused === false &&
            typeof current.duration === 'number' && current.duration > 0 &&
            typeof current.position === 'number' && current.duration - current.position > 10) {
          delay = 500;
        }
        if (!ended) interval = setTimeout(watch, delay);
      };
      void watch();
    }
    return {
      adopt: followBoundary,
      observe,
      async pauseIfPlaying() {
        // A missing or paused heartbeat cannot establish that every YouTube
        // tab is silent. The extension checks and confirms the pause itself.
        if ((await observe()).connected) await command('/home/tv/takeover');
      },
      async start(next, onEnded, signal, onFailure, position, continuation, onUncertainEnd, onIdentified, onNative,
          boundary = false) {
        entry = next;
        // A launch whose provider playlist already exists opens that playlist
        // (never a one-song Mix); the rest is delivered one-way afterward.
        const url = 'https://music.youtube.com/watch?v=' + encodeURIComponent(entry.videoId) +
          (entry.nativePlaylist ? '&list=' + encodeURIComponent(entry.nativePlaylist) +
            '&index=' + (Number.isSafeInteger(entry.nativeIndex) ? entry.nativeIndex : 0) : '') +
          (position > 0 ? '&t=' + Math.floor(position) : '');
        const dispatch = command('/play', {
              signal: AbortSignal.any([signal, AbortSignal.timeout(10000)]),
              headers: {'Content-Type': 'application/json', 'X-Playback-Client': clientAsset},
              body: JSON.stringify({url, continuation, generated: entry.generated === true, mixed: true,
                playlistId: entry.playlistId ?? null, occurrenceId: entry.occurrenceId ?? null,
                albumId: entry.albumId ?? null,
                radioLaunchId: entry.radioLaunchId, playbackId: entry.playbackIntentId}),
        });
        let playbackId = entry.playbackIntentId;
        if (playbackId) {
          // The app supplied this request identity before dispatch. A held or
          // lost HTTP receipt cannot delay the writer queue or worker startup,
          // and cannot authorize replaying or pausing uncertain current audio.
          void dispatch.catch(error => {
            if (!signal.aborted) console.debug('Playback dispatch receipt unavailable', error);
          });
        } else ({playback_id: playbackId} = await dispatch);
        if (!playbackId) throw new Error('Playback dispatch response has no request token.');
        signal.throwIfAborted();
        onIdentified?.(playbackId);
        // The receipt identifies the intent, not its completion. Execution and
        // retries stay in the extension; only a mixed-source crossing monitors.
        followBoundary(entry, onEnded, playbackId, boundary, onUncertainEnd, onNative);
        return {playbackId, pending: true};
      },
      seek,
      async setPaused(paused) {
        const params = new URLSearchParams({
          action: paused ? 'pause' : 'play', videoId: entry.videoId,
        });
        await command('/now-playing/toggle?' + params);
      },
      async stop({pause = true, handoff = false} = {}) {
        watching?.abort();
        watching = null;
        watchTarget = null;
        clearTimeout(interval);
        if (entry && pause) {
          // Source crossings require silence before starting local output.
          // An ordinary stop only dispatches Pause, with no extension reply.
          try {
            if (handoff) await command('/home/tv/takeover');
            else await command('/now-playing/toggle?' + new URLSearchParams({action: 'pause', videoId: entry.videoId}));
          } catch (error) {
            // If the extension bridge is explicitly disconnected, no YouTube
            // player is reachable to pause; release cleanly instead of trapping.
            const status = await observe().catch(() => null);
            if (status?.connected !== false) throw error;
          }
        }
        if (pause) entry = null;
      },
    };
  }

  window.playbackController = new PlaybackController({rememberQueue: true});
  window.playbackController.clientAsset = clientAsset;

  document.addEventListener('click', event => {
    const play = event.target.closest?.('[data-mixed-playlist], [data-mixed-index]');
    if (!play) return;
    const group = play.closest('[data-mixed-tracks]');
    const entries = JSON.parse(play.dataset.mixedPlaylist || group.dataset.mixedTracks);
    const index = Number(play.dataset.mixedIndex || 0);
    const status = (group || play.parentElement).querySelector('[data-mixed-action-status]');
    if (status) status.textContent = '';
    window.playbackController.play(entries, index, message => {
      if (status) status.textContent = message;
    }).catch(error => console.debug('Playback unavailable', error));
  });
})();
