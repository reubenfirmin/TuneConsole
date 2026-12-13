function trackDetails(videoId, status, recordingId = null) {
  return {
    videoId, recordingId, status, busy: false, playingRequest: false, error: '', destroyed: false,
    init() {
      this.status = window.tcRatings.current(this) || this.status;
    },
    destroy() { this.destroyed = true; },
    ratingChanged(detail) {
      if (this.recordingId && detail.recordingId ? detail.recordingId === this.recordingId :
          this.videoId && detail.videoId === this.videoId) {
        this.status = detail.likeStatus || (detail.liked ? 'LIKE' :
          this.status === 'LIKE' ? 'INDIFFERENT' : this.status);
      }
    },
    async play() {
      if (this.playingRequest) return;
      this.playingRequest = true; this.error = '';
      try {
        await tcPlaySong({recording_id: this.recordingId, video_id: this.videoId});
      } catch (error) {
        console.debug('[Track playback] request not confirmed', error);
        if (!this.destroyed) this.error = 'Playback not started.';
      } finally { this.playingRequest = false; }
    },
    async rate(want) {
      const desired = this.status === want ? 'INDIFFERENT' : want;
      this.status = desired;
      const entry = window.playbackController?.state?.()?.entry;
      return window.tcRatings.enqueue({videoId: this.videoId, recordingId: this.recordingId,
        likeStatus: desired, listeningChoice: entry?.listeningChoice || ''});
    }
  };
}

// Group timestamps in the browser's calendar, including daylight-saving changes.
// Observation-only rows use the same saved timestamp as the former history table.
function trackListeningHistory(timestamps) {
  return {
    markup: '',
    init() {
      const days = new Map();
      for (const timestamp of timestamps) {
        const at = new Date(timestamp * 1000);
        const day = Date.UTC(at.getFullYear(), at.getMonth(), at.getDate());
        if (!days.has(day)) days.set(day, []);
        days.get(day).push(at);
      }
      const entries = [...days].sort(([a], [b]) => a - b);
      this.markup = window.tcSeries.stemTimeline(entries);
    }
  };
}
