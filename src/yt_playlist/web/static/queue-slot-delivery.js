// Deliver small, idempotent app queue commands independently of playback.
// Domain adapters choose the payload; provider observations and command
// completion are deliberately absent from this shared transport boundary.
(() => {
  if (window.deliverQueueSlots) return;
  window.deliverQueueSlots = (path, payloadFor) => {
    let current = null;

    function deliver(entry) {
      const payload = payloadFor(entry);
      const identity = payload ?
        JSON.stringify([entry.playlistId, entry.occurrenceId, entry.radio?.episode_id ?? null]) : null;
      if (identity === current?.identity) return;
      current?.controller.abort();
      clearTimeout(current?.timer);
      current = null;
      if (!identity) return;

      const intent = current = {identity, controller: new AbortController(), timer: null, attempts: 0};
      const send = async () => {
        if (current !== intent || intent.controller.signal.aborted) return;
        try {
          // One-way app command. No source/video, actual output or extension
          // completion participates, and neither Play nor initial prep waits.
          // Its response is not fed back into the player or domain presentation.
          const clientAsset = window.playbackController?.clientAsset;
          const response = await fetch(path, {method: 'POST',
            headers: {'Content-Type': 'application/json',
              ...(clientAsset ? {'X-Playback-Client': clientAsset} : {})},
            body: JSON.stringify(payload),
            keepalive: true,
            signal: AbortSignal.any([intent.controller.signal, AbortSignal.timeout(3500)]),
          });
          if (response.ok || (response.status >= 400 && response.status < 500 && response.status !== 429)) return;
          throw new Error('Queue slot delivery unavailable');
        } catch (error) {
          if (current !== intent || intent.controller.signal.aborted) return;
          console.debug('Queue slot delivery deferred', error);
          // Retry only this idempotent internal slot command, never an extension
          // acknowledgement. Stop or a newer app slot cancels pending delivery.
          if (++intent.attempts < 3) intent.timer = setTimeout(send, 500 * intent.attempts);
        }
      };
      void send();
    }

    window.addEventListener('queue-playing-slot', event => deliver(event.detail?.entry));
    // Assets can be loaded after a queue was already adopted by a retained app
    // document. Observe its app identity once; no provider lookup or history poll.
    deliver(window.playbackController?.state()?.entry);
  };
})();
