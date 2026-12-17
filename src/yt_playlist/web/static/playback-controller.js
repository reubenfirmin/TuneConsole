// YouTube commands are one-way intents. The extension owns their execution;
// Now Playing only updates presentation, never preparation or command retries.
// Only a YouTube/local source crossing may monitor output to prevent overlap.
(() => {
  if (window.playbackController) return;
  // Capture the executing asset once. Navigation can advertise newer assets
  // while deliberately retaining this controller and its playing output.
  const clientAsset = document.currentScript?.src || 'embedded-controller';
  const {
    LOCAL_AUDIO_PREFIX,
    UnplayableOccurrence,
    matchesYouTubePlayback,
    newCaptureId,
    localSource,
    youtubeSource,
    createOwnershipLock,
  } = window.playbackSources;
  const {QUEUE_KEY, createListenLedger, restoreQueueState, checkpointQueueState} = window.playbackStorage;
  const {createRadioCoordinator} = window.playbackRadio;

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
    #nativeAction = null;
    #playingSlot = null;
    #sources;
    #report;
    #rememberQueue;
    #listens;
    #ownership;
    #radio;

    constructor({local, youtube = youtubeSource(clientAsset), report, rememberQueue = false} = {}) {
      this.#sources = {local, youtube};
      this.#report = report ?? (state => window.dispatchEvent(new CustomEvent('playback-state', {detail: state})));
      this.#rememberQueue = rememberQueue;
      this.#listens = createListenLedger({
        getCurrentListen: () => this.#current?.listen,
        onCheckpoint: () => this.#checkpoint(),
      });
      this.#ownership = createOwnershipLock({
        onRelease: () => this.stop(),
        isIdle: () => !(this.#current && !this.#current.restored),
      });
      this.#radio = createRadioCoordinator({
        clientAsset,
        getCurrent: () => this.#current,
        setEntries: entries => { this.#entries = entries; },
        getSelection: () => this.#selection,
        nextSelection: () => ++this.#selection,
        isPauseRequested: () => this.#pauseRequested,
        isStarting: () => Boolean(this.#starting),
        flushProgress: () => this.#flushLocalProgress(),
        play: (entries, index, onBusy) => this.play(entries, index, onBusy),
        followYouTubeBoundary: current => this.#followYouTubeBoundary(current),
        publish: () => this.#publish(),
      });
      this.#listens.load();
      if (rememberQueue) {
        this.#restore();
        window.addEventListener('pagehide', () => {
          this.#flushLocalProgress();
          this.#listens.clearTimers();
          if (this.#current && !this.#current.restored) this.#checkpoint();
          this.#commandEvent(this.#current, 'playback_ended');
        });
        window.addEventListener('storage', event => {
          if (event.key !== QUEUE_KEY || this.#ownership.hasLock() || (this.#current && !this.#current.restored)) return;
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
      window.addEventListener('tv-playback-state', () => this.#ownership.releaseIfIdle());
      window.addEventListener('online', () => this.#listens.retryAll());
      window.addEventListener('local-song-metadata-updated', ({detail}) => {
        const {localId, ...metadata} = detail;
        const matches = entry => entry?.source === 'local' && entry.mediaUrl === LOCAL_AUDIO_PREFIX + localId;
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
      this.#listens.retryAll();
    }

    #restore() {
      const restored = restoreQueueState(this.#listens);
      this.#entries = restored.entries;
      this.#current = restored.current;
      if (restored.hasPauseRequested) this.#pauseRequested = restored.pauseRequested;
    }

    #checkpoint() {
      if (!this.#rememberQueue) return;
      checkpointQueueState(this.#current, this.#entries, this.#pauseRequested);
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
      this.#ownership.releaseIfIdle();
    }

    #publishPlayingSlot() {
      const selected = this.#current?.entry;
      const entry = Number.isSafeInteger(selected?.playlistId) && selected.playlistId > 0 &&
        Number.isSafeInteger(selected?.occurrenceId) && selected.occurrenceId > 0 ? {
          playlistId: selected.playlistId, occurrenceId: selected.occurrenceId,
          recordingId: selected.recordingId,
          ...(selected.radio?.episode_id ? {radio: {episode_id: selected.radio.episode_id,
            ...(this.#current.nativeObservation ? {forwardOnly: true} : {}),
            ...(this.#current.previousExit ? {previous: this.#current.previousExit} : {})}} : {}),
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

    #commandEvent(current, kind) {
      if (current?.entry.source !== 'local' || !current.started) return;
      const localId = current.entry.localId || (current.entry.mediaUrl?.startsWith(LOCAL_AUDIO_PREFIX)
        ? current.entry.mediaUrl.slice(LOCAL_AUDIO_PREFIX.length) : null);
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
      const previousExit = !resuming && !previous?.radioExit && entry?.radio?.episode_id
        ? this.radioInterruption(entry.radio.episode_id) : undefined;
      this.#current = entry ? {entry, index, paused: true, position, continuation} : null;
      if (previousExit) this.#current.previousExit = previousExit;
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
            params.set('media_id', previous.entry.mediaUrl.slice(LOCAL_AUDIO_PREFIX.length));
          } else if (position > 0 && previous?.entry.videoId) {
            params.set('video_id', previous.entry.videoId);
          }
        } else if (entry.verifiedVideoId) {
          const alternative = encodeURIComponent(entry.verifiedVideoId);
          resolveUrl = `/playback/local-alternative/${alternative}`;
          params = new URLSearchParams({
            media_id: entry.mediaUrl.slice(LOCAL_AUDIO_PREFIX.length),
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
          if (entry.recordingReference) {
            const listen = previous?.listen;
            start.listen = resuming && Array.isArray(listen?.ranges) && listen.mediaUrl === entry.mediaUrl &&
              listen.recording === entry.recordingReference ? listen : {
                id: newCaptureId(), mediaUrl: entry.mediaUrl, recording: entry.recordingReference, ranges: [],
              };
            if (start.listen.pending) this.#listens.remember(start.listen);
          }
          this.#sources.local ??= localSource(progress => {
            const current = this.#current;
            if (current?.entry.source !== 'local' || (!current.started && current.acquiredAt === undefined)) return;
            const previousInterval = Math.floor(current.position / 5);
            current.position = progress.position;
            this.#listens.observeRange(current, progress);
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
        }, position, continuation, playbackId => {
          if (this.#current !== start || signal.aborted) return;
          // A document can leave after /play accepts this request but before
          // output is ready. Retain its transport identity for the next page.
          start.playbackId = playbackId;
          start.awaitingOutput = true;
          this.#checkpoint();
        });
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
      // The extension can report output before the Play receipt arrives.
      const audio = window.playbackStatus?.audioSnapshot;
      if (entry.source === 'youtube' && !signal.aborted && audio && start.playbackId &&
          (audio.now_playing?.playback_id === start.playbackId || audio.last_end?.playback_id === start.playbackId)) {
        this.observeYouTube(audio, performance.now());
      }
    }

    #flushLocalProgress() {
      if (this.#current?.entry.source === 'local' &&
          (this.#current.started || this.#current.acquiredAt !== undefined)) {
        this.#sources.local?.reportProgress?.();
      }
    }

    async #releaseSource(current, {handoff = false} = {}) {
      // Source handoffs deliberately pause the outgoing audio. Its heartbeat
      // must not turn that internal pause into a request to pause the queue.
      // Explicit Pause commands still update #pauseRequested immediately.
      if (current.entry.source === 'local') this.#sources.local?.reportProgress?.();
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

    radioInterruption(episode) {
      return this.#radio.radioInterruption(episode);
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
      const {occurrenceId, radio, guestRadio} = current.entry;
      // Radio owns its future. Ask after every occurrence so a stream or
      // tuning change can replace unplayed songs without restarting audio.
      if (guestRadio || radio || (index === entries.length && occurrenceId)) {
        this.#flushLocalProgress();
        const request = this.#refill = new AbortController();
        try {
          const outcome = await this.#radio.fetchContinuation(current, {
            automatic, reconcileRemoteEnd, request, selection,
          });
          if (outcome.status === 'aborted' || selection !== this.#selection) return;
          if (outcome.status === 'deferred') {
            if (automatic) this.#deferRadioContinuation(current, outcome.retry);
            return;
          }
          this.#continuationFailures = 0;
          if (guestRadio || radio) entries = [...entries.slice(0, index), ...outcome.batch];
          else {
            const queued = new Set(entries.map(entry => entry.occurrenceId));
            entries = [...entries, ...outcome.batch.filter(entry => !queued.has(entry.occurrenceId))];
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
        // native boundary. Adopt its independent playing observation.
        this.#entries = entries;
        this.#followYouTubeBoundary(current);
        current.awaitingNative = true;
        this.#publish();
        return;
      }
      if (selection === this.#selection && this.#current === current) return this.#move(index, entries, 0, true);
    }

    play(items, index = 0, onBusy) {
      return this.#ownership.whileOwned(() => {
        this.#radio.cancelPendingLaunch(items[index]?.radioLaunchId);
        const selection = ++this.#selection;
        this.#clearContinuationRetry();
        this.#continuationFailures = 0;
        this.#starting?.abort();
        this.#refill?.abort();
        this.#pauseRequested = false;
        return this.#manage(async () => {
          if (selection !== this.#selection) return;
          const previous = this.#current;
          if (previous) previous.releasing = true;
          try {
            await this.#radio.leaveRadio(items[index]?.radio?.episode_id);
          } finally {
            if (previous) previous.releasing = false;
          }
          if (selection !== this.#selection) return;
          window.tvPlaybackControls?.release();
          return this.#move(index, [...items]);
        });
      }, onBusy, true);
    }

    newIntentId() { return newCaptureId().replaceAll('-', ''); }

    async startGenerated(tracks, launchId, name, playbackIntentId) {
      this.#radio.cancelPendingLaunch();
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

    reconcileRadioLaunch(launchId, request = {}) {
      return this.#radio.reconcileLaunch(launchId, request);
    }

    cancelRadioLaunch(launchId) {
      return this.#radio.cancelLaunch(launchId);
    }

    startRadio(request, onBusy) {
      return this.#radio.startRadio(request, onBusy);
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
      this.#radio.cancelPendingLaunch();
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
        } else if (current.entry.source === 'youtube') {
          const duration = current.entry.duration;
          current.position = Math.max(0, Math.min(seconds, Number.isFinite(duration) ? duration : seconds));
          this.#checkpoint();
        }
      });
    }

    #hasLocalSuccessor(current) {
      return this.#entries[current.index + 1]?.source === 'local' || current.entry.localAfter === true;
    }

    #followYouTubeBoundary(current) {
      if (current.entry.source !== 'youtube') return;
      this.#sources.youtube.adopt?.(current.entry);
      // The queue can reveal a local successor after the end event.
      this.#checkBoundary(current, window.playbackStatus?.audioSnapshot);
    }

    #checkBoundary(current, data) {
      if (!data?.connected || current.releasing || current.contextPaused || current.endHandled ||
          !this.#hasLocalSuccessor(current)) return;
      const {videoId} = current.entry;
      const matches = event => event?.video_id === videoId &&
        matchesYouTubePlayback(event, videoId, current.playbackId, !!current.playbackId);
      const retained = data.resumable_player;
      const playing = data.now_playing || (retained?.snapshot_age < 300 && retained.playback_id ? retained : null);
      // Other tabs restore the same saved queue. Only the audio owner may
      // start the local successor when the end is broadcast to everyone.
      const advance = uncertain => this.#ownership.whileOwned(() => this.#advance(current, true, uncertain));
      if (matches(data.last_end) || (playing?.ended && matches(playing))) {
        clearTimeout(current.uncertainTimer);
        current.endHandled = true;
        void advance(false);
      } else if (!matches(data.uncertain_end)) {
        clearTimeout(current.uncertainTimer);
        current.uncertainTimer = null;
      } else if (!current.uncertainTimer) {
        // An ambiguous end for a repeated source still requires a confirmed
        // pause before local audio can start. Resumed output cancels this.
        current.uncertainTimer = setTimeout(() => {
          if (this.#current === current && this.#hasLocalSuccessor(current)) {
            void advance(true);
          }
        }, 8000);
      }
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
          if (current.entry.radio && !localAfter && this.#entries[current.index + 1]?.source === 'local') {
            this.#entries = this.#entries.slice(0, current.index + 1);
            this.#checkpoint();
            this.#followYouTubeBoundary(current);
          }
          if (localAfter !== (current.entry.localAfter === true)) {
            current.entry = {...current.entry, localAfter};
            this.#checkpoint();
            this.#followYouTubeBoundary(current);
          }
        }
        if (current.awaitingOutput && !this.#pauseRequested && !current.pauseCommand) {
          if (playing.output_ready && playing.paused === false && !playing.ended &&
              !playing.muted && !playing.tab_muted && playing.volume !== 0) {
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
      return current.restored ? this.#ownership.whileOwned(reconcile) : reconcile();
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
      const next = this.#current = {entry: this.#entries[index], index, paused: false, nativeObservation: true,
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
        // Music can keep the same playback token while replaying an earlier
        // queue row. Only explicit player commands can rewind an episode.
        const radio = local.entry.radio;
        const observed = this.#nativeContextEntry(local, playing)?.radio;
        if (radio?.episode_id && observed?.episode_id === radio.episode_id &&
            Number.isInteger(observed.position) && Number.isInteger(radio.position) &&
            observed.position < radio.position) return;
        if (!this.#starting && !local.releasing && !local.pauseCommand &&
            Number.isFinite(age) && age >= 0 && age < 8 &&
            (local.acquiredAt === undefined || requestedAt - age * 1000 >= local.acquiredAt) &&
            this.#pauseUnrelatedYouTube(local, {connected: data.connected, playing})) return;
        if (!this.#starting && !this.#nativeYouTubeEntry(local, {connected: data.connected, playing})) {
          this.#checkBoundary(local, data);
        }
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
          if (this.#current !== local || this.#starting || local.releasing || local.pauseCommand) return;
          const recovering = local.failed || local.pauseFromFailure;
          if (recovering && playing.ended !== true &&
              (!local.pauseFromFailure || playing.video_id !== local.entry.videoId ||
                !playing.output_ready || playing.paused ||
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
          if (playing.ended === true) {
            local.awaitingOutput = false;
            local.paused = true;
            if (Number.isFinite(playing.position)) local.position = playing.position;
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
        return local.restored ? this.#ownership.whileOwned(reconcile) : reconcile();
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

    command(action, expectedVideo, ratingAdvance = false) {
      const native = this.nativeStatus();
      const actual = native?.connected && native.now_playing;
      const resumable = native?.connected && !actual &&
        native.resumable_player?.ended !== true && native.resumable_player;
      const nativePlaying = actual || resumable;
      const contextEntry = this.#current ? this.#nativeContextEntry(this.#current, actual) : null;
      const localNext = action === 'next' && this.#current?.entry.source === 'youtube' &&
        !this.#current.contextPaused &&
        (this.#hasLocalSuccessor(this.#current) || contextEntry?.localAfter === true) &&
        (!expectedVideo || this.#current.entry.videoId === expectedVideo) &&
        (!actual?.video_id || matchesYouTubePlayback(actual, this.#current.entry.videoId, this.#current.playbackId));
      const observedLocalNext = !localNext && action === 'next' && actual?.video_id &&
        actual.queue_entry?.source === 'youtube' && actual.queue_entry.localAfter === true &&
        (!expectedVideo || actual.video_id === expectedVideo) &&
        (!this.#current || this.#current.entry.source !== 'youtube' ||
          !matchesYouTubePlayback(actual, this.#current.entry.videoId, this.#current.playbackId));
      if (observedLocalNext) {
        return this.#ownership.whileOwned(() => {
          const adopted = {
            entry: {...actual.queue_entry, localAfter: true},
            index: 0,
            paused: false,
            position: Number.isFinite(actual.position) ? actual.position : 0,
            continuation: true,
          };
          this.#entries = [adopted.entry];
          this.#current = adopted;
          this.#adoptYouTube(adopted, actual.playback_id, performance.now());
          this.#starting?.abort();
          this.#pauseRequested = false;
          adopted.ratingAdvance = ratingAdvance;
          return this.#advance(adopted);
        });
      }
      if (!localNext && action === 'next' && actual?.video_id &&
          (!expectedVideo || actual.video_id === expectedVideo)) {
        // A YouTube Skip is an extension command, even while an app queue is
        // attached. Its song-change event will advance that queue. Do not
        // call /radio/continue or wait for a native skip acknowledgement here.
        if (this.#nativeAction && this.#nativeAction.videoId === actual.video_id &&
            this.#nativeAction.paused === actual.paused) return this.#nativeAction.promise;
        const pending = this.#nativeAction = {
          videoId: actual.video_id, paused: actual.paused,
          promise: this.#controlNative(action, native, actual, expectedVideo, ratingAdvance)
            .catch(error => { console.debug('Skip dispatch failed', error); return false; })
            .finally(() => {
              if (this.#nativeAction === pending) this.#nativeAction = null;
            }),
        };
        return pending.promise;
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
            this.#current.ratingAdvance = ratingAdvance;
            return this.#advance(this.#current);
          }
          return this.#setPaused(action === 'toggle' ? !this.#pauseRequested : action === 'pause');
        };
        return current.restored ? this.#ownership.whileOwned(control) : control();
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
      if ((action === 'play' && playing.paused === false) ||
          (action === 'pause' && playing.paused === true)) return true;
      if (this.#nativeAction && this.#nativeAction.videoId === playing.video_id &&
          this.#nativeAction.paused === playing.paused) return this.#nativeAction.promise;
      const pending = this.#nativeAction = {
        videoId: playing.video_id, paused: playing.paused,
        promise: this.#enqueue(() => {
          const current = this.nativeStatus();
          const target = current?.connected && (current.now_playing ||
            (current.resumable_player?.ended !== true && current.resumable_player));
          if (!current || current.last_known_player || !target?.video_id) return false;
          if (!untargetedToggle && (target.video_id !== playing.video_id ||
              target.playback_id !== playing.playback_id ||
              (playing.playlist_ytm_id && target.playlist_ytm_id !== playing.playlist_ytm_id) ||
              (playing.queue_item?.index != null && target.queue_item?.index != null &&
               target.queue_item.index !== playing.queue_item.index))) return false;
          return this.#controlNative(action, current, target, expectedVideo, ratingAdvance);
        })
          .catch(error => { console.debug('Playback command dispatch unavailable', error); return false; })
          .finally(() => {
            if (this.#nativeAction === pending) this.#nativeAction = null;
          }),
      };
      return pending.promise;
    }

    async #controlNative(action, status, playing, expectedVideo = null, ratingAdvance = false) {
      const videoId = playing.video_id;
      const controller = new AbortController();
      const options = {method: 'POST', signal: controller.signal};
      let url = '/now-playing/next';
      let body = {videoId, ...(ratingAdvance ? {ratingAdvance: true} : {})};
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
      return this.#ownership.whileOwned(async () => {
        const selection = ++this.#selection;
        const isCurrent = () => selection === this.#selection;
        this.#starting?.abort();
        let result;
        await this.#enqueue(async () => {
          if (!isCurrent()) throw new Error('Playback selection changed');
          await this.#radio.leaveRadio(radioEpisode);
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
