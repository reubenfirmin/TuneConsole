// Saved playlist maintenance follows the same app occurrence for local and
// YouTube audio. The backend selects applicable jobs, including First Sounds;
// neither this adapter nor those jobs depend on an extension acknowledgement.
(() => {
  if (window.playlistQueueAdapter) return;
  window.playlistQueueAdapter = {};
  window.deliverQueueSlots('/playlists/playing-slot', entry => {
    return !entry?.radio?.episode_id &&
      Number.isSafeInteger(entry?.playlistId) && entry.playlistId > 0 &&
      Number.isSafeInteger(entry?.occurrenceId) && entry.occurrenceId > 0 ?
      {playlist_id: entry.playlistId, occurrence_id: entry.occurrenceId} : null;
  });
})();
