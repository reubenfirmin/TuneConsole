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
      const escape = value => String(value).replace(/[&<>"']/g,
        c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
      const days = new Map();
      for (const timestamp of timestamps) {
        const at = new Date(timestamp * 1000);
        const day = Date.UTC(at.getFullYear(), at.getMonth(), at.getDate());
        if (!days.has(day)) days.set(day, []);
        days.get(day).push(at);
      }
      const entries = [...days].sort(([a], [b]) => a - b);
      if (!entries.length) return;
      const first = entries[0][0], last = entries.at(-1)[0];
      const length = Math.round((last - first) / 86400000) + 1;
      const slot = 880 / length;
      const maximum = Math.max(...entries.map(([, times]) => times.length));
      const top = maximum <= 4 ? maximum : Math.ceil(maximum / 4) * 4;
      const x = day => 60 + ((day - first) / 86400000 + .5) * slot;
      const label = day => new Date(day).toLocaleDateString(undefined,
        {year: 'numeric', month: 'short', day: 'numeric', timeZone: 'UTC'});
      const ticks = [...new Set([0, .25, .5, .75, 1].map(f => Math.round(f * (length - 1))))];
      const grid = [...new Set([0, Math.round(top / 2), top])].map(count => {
        const y = 180 - count / top * 150;
        return `<line class="track-history-grid" x1="60" x2="940" y1="${y}" y2="${y}"/>` +
          `<text class="track-history-axis" x="46" y="${y + 4}" text-anchor="end">${count}</text>`;
      }).join('');
      const marks = entries.map(([day, times], index) => {
        const center = x(day), y = 180 - times.length / top * 150;
        // Split the whole plot at adjacent dates' midpoints: hovering a gap
        // selects its nearest recorded day, even across years of sparse history.
        const left = index ? (x(entries[index - 1][0]) + center) / 2 : 60;
        const right = index + 1 < entries.length ? (center + x(entries[index + 1][0])) / 2 : 940;
        const dates = times.sort((a, b) => a - b).map(at => at.toLocaleString(undefined,
          {year: 'numeric', month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit'}));
        const description = `${times.length} ${times.length === 1 ? 'listen' : 'listens'} · ${dates.join('; ')}`;
        return `<g class="track-history-day" tabindex="0" aria-label="${escape(description)}" ` +
          `data-day="${new Date(day).toISOString().slice(0, 10)}" data-count="${times.length}" ` +
          `data-tip="${escape(JSON.stringify({text: description}))}">` +
          `<rect class="track-history-hit" x="${left}" y="25" width="${right - left}" height="155"/>` +
          `<line class="track-history-stem" x1="${center}" x2="${center}" y1="${y}" y2="180"/>` +
          `<circle class="track-history-point" cx="${center}" cy="${y}" r="5"/></g>`;
      }).join('');
      const axis = ticks.map((offset, index) => {
        const day = first + offset * 86400000;
        const anchor = ticks.length === 1 ? 'middle' : index === 0 ? 'start' : index === ticks.length - 1 ? 'end' : 'middle';
        return `<text class="track-history-axis" x="${x(day)}" y="210" text-anchor="${anchor}">${escape(label(day))}</text>`;
      }).join('');
      this.markup = `<svg viewBox="0 0 1000 230" role="group" aria-label="Listening history by date">${grid}${marks}${axis}</svg>`;
    }
  };
}
