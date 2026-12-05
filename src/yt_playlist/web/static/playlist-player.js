// Playlist headers follow the shared status; a song match alone is not a queue match.
function playlistPlayback(playlist, id = null, firstVideo = null) {
  return {
    active: false,
    playing: false,
    busy: false,
    init() { this.apply(); },
    apply() {
      const status = window.playbackController.nativeStatus();
      const song = status?.connected && (status.now_playing || status.resumable_player);
      const current = window.playbackController.state();
      this.active = !!((id && current?.entry.playlistId === id) || (playlist && song?.video_id && song.playlist_ytm_id === playlist
        && song.source?.kind !== 'radio' && song.source?.kind !== 'tv'));
      this.playing = this.active && (current ? current.paused === false : song?.paused === false);
    },
    async play() {
      if (this.busy) return;
      this.apply();
      this.busy = true;
      try {
        if (!this.active) {
          if (playlist) {
            // A playlist-only watch URL can select row one without starting its
            // media. Use the confirmed mirror's first YouTube video to start its queue.
            const target = new URL('https://music.youtube.com/watch');
            if (firstVideo) target.searchParams.set('v', firstVideo);
            target.searchParams.set('list', playlist);
            await window.tcPlay(target.href);
          }
          else if (id) await window.tcPlayPlaylist(id);
          return;
        }
        await window.playbackController.command(this.playing ? 'pause' : 'play');
      } finally {
        this.busy = false;
      }
    },
  };
}
