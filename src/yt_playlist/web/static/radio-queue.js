// Radio owns stream refill, alternative expiry and saved/YouTube playlist
// worker jobs. Its input is the app queue slot, never a provider report.
(() => {
  if (window.radioQueueAdapter) return;
  window.radioQueueAdapter = {};
  window.deliverQueueSlots('/radio/rotate', entry => {
    const episode = entry?.radio?.episode_id;
    return typeof episode === 'string' && episode &&
      Number.isSafeInteger(entry?.playlistId) && entry.playlistId > 0 &&
      Number.isSafeInteger(entry?.occurrenceId) && entry.occurrenceId > 0 ?
      {episode_id: episode, occurrence_id: entry.occurrenceId,
        ...(entry.radio.forwardOnly ? {forward_only: true} : {}),
        ...(entry.radio.previous ? {previous: entry.radio.previous} : {})} : null;
  });
})();
