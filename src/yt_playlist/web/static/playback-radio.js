(() => {
  if (window.playbackRadio) return;

  const {newCaptureId} = window.playbackSources;

  function createRadioCoordinator(host) {
    const radioLaunches = new Map();

    function radioExit(current, reason) {
      const listen = current?.listen;
      if (!listen?.startedAt) return {reason};
      return {
        reason, capture: listen.id, started: listen.startedAt,
        audible: listen.ranges.reduce((total, [start, end]) => total + end - start, 0),
      };
    }

    function radioInterruption(episode) {
      host.flushProgress?.();
      const current = host.getCurrent();
      if (current?.entry.radio?.episode_id === episode && current?.listen?.startedAt)
        return {occurrence_id: current.entry.occurrenceId, exit: radioExit(current, 'interrupted')};
    }

    async function leaveRadio(nextEpisode) {
      let episode = host.getCurrent()?.entry.radio?.episode_id;
      if (!episode && !nextEpisode) {
        // A fresh tab has no local queue, but On Air can still own playback on
        // the server. Resolve that episode before another source takes over.
        const state = await window.playbackStatus?.currentAudio?.();
        episode = state?.radio_episode;
      }
      if (!episode || episode === nextEpisode) return;
      // Replacing On Air ends its session as well as its audio queue. Keep this
      // in the shared player so files and YouTube have the same lifecycle.
      const response = await fetch('/radio/stop', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({episode_id: episode, ...radioInterruption(episode)}),
        signal: AbortSignal.timeout(3500),
      });
      if (!response.ok) throw new Error('Radio handoff was not confirmed');
      const state = await response.json();
      if (!state.ok) throw new Error('Radio handoff was not confirmed');
      window.dispatchEvent(new CustomEvent('radio-state', {detail: state}));
    }

    function pruneLaunches() {
      if (radioLaunches.size <= 32) return;
      const selection = host.getSelection();
      for (const [id, launch] of radioLaunches) {
        if (radioLaunches.size <= 32) break;
        if (launch.finished || launch.cancelled || launch.selection !== selection) {
          radioLaunches.delete(id);
        }
      }
    }

    function cancelPendingLaunch(keepId) {
      const selection = host.getSelection();
      for (const [launchId, launch] of radioLaunches) {
        if (launchId === keepId || launch.finished || launch.cancelled || launch.selection !== selection) continue;
        launch.cancelled = true;
        // A newer explicit choice cancels the application job, independently
        // of observations. Cancellation never pauses the newer source.
        void fetch('/radio/stop', {
          method: 'POST', headers: {'Content-Type': 'application/json'},
          body: JSON.stringify({launch_id: launchId}), signal: AbortSignal.timeout(8000),
        }).catch(error => console.debug('Superseded Radio launch cancellation unavailable', error));
      }
    }

    function attachLaunch(launchId, state) {
      const current = host.getCurrent();
      const saved = state.entries?.[0];
      if (!state.ok || !saved || !current || current.entry.radioLaunchId !== launchId) return;
      if (saved.recordingId !== current.entry.recordingId) throw new Error('Radio seed changed');
      // A saved job result supplies identity, never another playback command.
      // Keep the dispatched source, token, position and local listening capture.
      current.entry = {
        ...saved, ...current.entry, playlistId: saved.playlistId,
        occurrenceId: saved.occurrenceId, playbackContext: saved.playbackContext, radio: saved.radio,
      };
      current.index = 0;
      host.setEntries([current.entry, ...state.entries.slice(1)]);
      host.followYouTubeBoundary(current);
      host.publish();
    }

    async function finishLaunch(launchId, state) {
      const launch = radioLaunches.get(launchId);
      const selection = host.getSelection();
      if (launch && (launch.cancelled || launch.selection !== selection))
        return {launch_id: launchId, pending: false, ok: false, cancelled: true};
      if (state.pending || state.launch_outcome === 'uncertain') return state;
      if (launch) launch.finished = true;
      if (state.ok && state.entries?.length && launch?.kind === 'playlist' && !launch.sent) {
        // Playlist launches have not dispatched a seed. Complete this original
        // selection once, even if its POST response was lost. This flag tracks
        // our sent intent, never an extension completion or media observation.
        launch.sent = true;
        const entries = state.entries.map(entry => ({...entry, radioLaunchId: launchId}));
        await host.play(entries);
        launch.selection = host.getSelection();
        if (host.getCurrent()?.entry.radioLaunchId !== launchId)
          return {launch_id: launchId, pending: false, ok: false, cancelled: true};
      } else {
        attachLaunch(launchId, state);
      }
      return state;
    }

    async function reconcileLaunch(launchId, request = {}) {
      // An interrupted POST has an unknown outcome. Read the original job;
      // retrying Play or resubmitting preparation would create a second launch.
      if (!radioLaunches.has(launchId)) {
        radioLaunches.set(launchId, {
          selection: host.getSelection(), kind: request.playlist_id != null ? 'playlist' : 'seed',
          sent: host.getCurrent()?.entry.radioLaunchId === launchId,
        });
        pruneLaunches();
      }
      const response = await fetch('/radio/launch/' + encodeURIComponent(launchId), {
        cache: 'no-store', signal: AbortSignal.timeout(8000),
      });
      if (!response.ok) throw new Error('Radio launch state unavailable');
      const state = await response.json();
      return finishLaunch(launchId, state);
    }

    async function cancelLaunch(launchId) {
      const response = await fetch('/radio/stop', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'}, body: JSON.stringify({launch_id: launchId}),
        signal: AbortSignal.timeout(8000),
      });
      if (!response.ok) throw new Error('Radio cancellation was not confirmed');
      const state = await response.json();
      if (state?.ok !== true || typeof state.active !== 'boolean')
        throw new Error('Missing Radio stop receipt');
      // This confirms cancellation of the application job, not media output.
      // A newer selection must not send the same confirmed Stop again. Lost
      // or rejected receipts retain the job so its original ID can be retried.
      const launch = radioLaunches.get(launchId);
      if (launch) launch.cancelled = true;
      return state;
    }

    async function startRadio(request, onBusy) {
      const post = async (path, data) => {
        const response = await fetch(path, {
          method: 'POST', signal: AbortSignal.timeout(45000),
          headers: {'Content-Type': 'application/json'}, body: JSON.stringify(data),
        });
        if (!response.ok) throw new Error('Radio request was not confirmed');
        return response.json();
      };
      if (radioLaunches.has(request.launch_id)) return reconcileLaunch(request.launch_id);
      if (request.playlist_id != null) {
        cancelPendingLaunch();
        const selection = host.nextSelection();
        radioLaunches.set(request.launch_id, {selection, kind: 'playlist', sent: false});
        pruneLaunches();
        try {
          return await finishLaunch(request.launch_id, await post('/radio/start', request));
        } catch (error) {
          if (selection !== host.getSelection()) return {ok: false};
          return reconcileLaunch(request.launch_id);
        }
      }

      // Dispatch the known seed before preparing its session. Its app-owned
      // request ID exists before HTTP dispatch, so neither a lost /play receipt
      // nor a YouTube heartbeat gates preparation or causes an audio replay.
      // Source-crossing silence remains part of the short source handoff.
      let current = host.getCurrent();
      if (!request.launch_id || current?.entry.radioLaunchId !== request.launch_id) {
        cancelPendingLaunch();
        const selection = host.nextSelection();
        const seed = await post('/radio/seed', request);
        if (!seed.ok) return seed;
        // Resolving a source must not overtake a newer song chosen meanwhile.
        if (selection !== host.getSelection()) return {ok: false};
        await host.play([{
          ...seed.entry, radioLaunchId: request.launch_id,
          playbackIntentId: newCaptureId().replaceAll('-', ''),
        }], 0, onBusy);
        current = host.getCurrent();
      }
      if (!current || host.isPauseRequested() || current.failed || host.isStarting() ||
          current.entry.radioLaunchId !== request.launch_id) {
        return {ok: false};
      }
      const selection = host.getSelection();
      radioLaunches.set(request.launch_id, {selection, kind: 'seed', sent: true});
      pruneLaunches();
      let state;
      try {
        // The seed plays from its own one-song playlist. Start adopts that
        // exact playlist instead of saving and creating a second one.
        state = await post('/radio/start', {
          ...request, recording_key: current.entry.recordingKey,
          seed_playback_id: current.playbackId || current.listen?.id || current.commandCapture,
          ...(Number.isSafeInteger(current.entry.playlistId) && current.entry.generated
            ? {seed_playlist_id: current.entry.playlistId} : {}),
        });
      } catch (error) {
        if (selection !== host.getSelection()) return {ok: false};
        return reconcileLaunch(request.launch_id);
      }
      state = await finishLaunch(request.launch_id, state);
      window.dispatchEvent(new CustomEvent('radio-state', {detail: state}));
      return state;
    }

    async function fetchContinuation(current, {automatic, reconcileRemoteEnd, request, selection}) {
      const {playlistId, occurrenceId, radio, guestRadio} = current.entry;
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
            host.flushProgress?.();
            current.radioExit ??= radioExit(current, current.unplayed ? 'failed' :
              current.ratingAdvance ? 'rating_advance' : !automatic ? 'skip' :
              reconcileRemoteEnd ? 'unknown' : 'completed');
            response = await fetch('/radio/continue', {
              method: 'POST', headers: {'Content-Type': 'application/json', 'X-Playback-Client': host.clientAsset},
              body: JSON.stringify({
                episode_id: radio.episode_id, occurrence_id: occurrenceId,
                exit: current.radioExit,
                ...(current.unplayed ? {unplayed: true, unplayed_reason: current.unplayedReason} : {}),
              }),
              signal,
            });
          } else {
            const params = new URLSearchParams({after: occurrenceId});
            if (current.entry.requestedSource && current.entry.requestedSource !== 'all') {
              params.set('source', current.entry.requestedSource);
            }
            response = await fetch(`/playback/playlist/${playlistId}/continuation?${params}`,
              {cache: 'no-store', signal});
          }
          if (selection !== host.getSelection()) return {status: 'aborted'};
          if (!response.ok) throw new Error('Queue continuation unavailable');
          const result = await response.json();
          if (request.signal.aborted || selection !== host.getSelection() || host.getCurrent() !== current)
            return {status: 'aborted'};
          if (radio && result.ok !== true) {
            // A stale episode or occurrence is not an empty future queue.
            window.dispatchEvent(new CustomEvent('radio-state', {detail: result}));
            return {
              status: 'deferred',
              retry: !result.episode_id || (result.episode_id === radio.episode_id && result.active !== false),
            };
          }
          if (!Array.isArray(result.entries)) throw new Error('Queue continuation has no entries');
          return {status: 'ok', batch: result.entries};
        } catch (error) {
          if (request.signal.aborted || selection !== host.getSelection()) return {status: 'aborted'};
          if (radio && attempt < 2) {
            await new Promise(resolve => setTimeout(resolve, 400 * (attempt + 1)));
            continue;
          }
          if (!radio) throw error;
          // The server may have committed the append before this reply
          // failed. Keep the occurrence so Next can retry the same ID.
          console.debug('Radio continuation deferred', error);
          return {status: 'deferred', retry: true};
        }
      }
      return {status: 'aborted'};
    }

    return {
      radioInterruption,
      leaveRadio,
      cancelPendingLaunch,
      reconcileLaunch,
      cancelLaunch,
      startRadio,
      fetchContinuation,
    };
  }

  window.playbackRadio = {createRadioCoordinator};
})();
